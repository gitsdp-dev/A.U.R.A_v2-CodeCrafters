//! Locate a single, fully visible chessboard in a Linux window capture.
//! A regular grid alone is insufficient. Verify both alternating square colors
//! across all ranks and files before returning desktop coordinates.

use buadive_cursor::RawBgraFrame;
use buadive_uia::Rect;

const STRIDE: usize = 3;
const MIN_SIDE: usize = 96;

/// A board may fill the crop exactly, so use the seven interior boundaries
/// rather than relying on any particular frame, toolbar or page background.
fn spans(votes: &[usize], max_side: usize) -> Option<Vec<(usize, usize)>> {
    let mut peaks = Vec::new();
    for (i, &v) in votes.iter().enumerate() {
        if v < MIN_SIDE / (2 * STRIDE) || i == 0 || votes[i - 1] == v {
            continue;
        }
        let neighborhood = &votes[i.saturating_sub(3)..(i + 4).min(votes.len())];
        if neighborhood.iter().any(|&n| n > v) {
            continue;
        }
        let plateau = votes[i..].iter().take_while(|&&n| n == v).count();
        if plateau <= 5 {
            peaks.push(i + plateau / 2);
        }
    }

    let mut spans = Vec::new();
    for (i, &first) in peaks.iter().enumerate() {
        for &last in &peaks[i + 1..] {
            let gap = last - first; // Six square widths.
            let cell = (gap + 3) / 6;
            if gap + 2 * cell > max_side + 2 || cell > first + 2 || last + cell > votes.len() + 2 {
                break;
            }
            if gap < MIN_SIDE * 6 / 8 {
                continue;
            }
            let strong = (0..=6).all(|n| {
                let center = first + (n * gap + 3) / 6;
                votes[center - 2..=center + 2]
                    .iter()
                    .any(|&v| v >= 4 * cell / STRIDE)
            });
            if strong {
                spans.push((first.saturating_sub(cell), (last + cell).min(votes.len())));
                // Dense, repeating wallpaper or a spreadsheet is ambiguous.
                if spans.len() > 96 {
                    return None;
                }
            }
        }
    }
    Some(spans)
}

fn contrast(a: &[u8], b: &[u8]) -> u16 {
    a[0].abs_diff(b[0]) as u16 + a[1].abs_diff(b[1]) as u16 + a[2].abs_diff(b[2]) as u16
}

fn alternating(shot: &RawBgraFrame, (l, r): (usize, usize), (t, b): (usize, usize)) -> bool {
    // Sample just inside the corners. The center often contains a piece and
    // coordinate labels may obscure one corner of an outer square.
    let mut squares = [[[0u8; 3]; 4]; 64];
    let mut colors = [[[0u8; 128]; 3]; 2];
    for (i, samples) in squares.iter_mut().enumerate() {
        let (file, rank) = (i % 8, i / 8);
        let parity = (file + rank) % 2;
        for (j, pixel) in samples.iter_mut().enumerate() {
            let x = l + (file * 8 + [1, 7][j % 2]) * (r - l) / 64;
            let y = t + (rank * 8 + [1, 7][j / 2]) * (b - t) / 64;
            let offset = 4 * (y * shot.width as usize + x);
            pixel.copy_from_slice(&shot.bgra[offset..offset + 3]);
            for c in 0..3 {
                colors[parity][c][i / 2 * 4 + j] = pixel[c];
            }
        }
    }
    let palette =
        colors.map(|channels| channels.map(|mut channel| *channel.select_nth_unstable(64).1));
    if contrast(&palette[0], &palette[1]) < 105 {
        return false;
    }
    let mut ranks = [0; 8];
    let mut files = [0; 8];
    let mut matches = 0;
    for (i, samples) in squares.iter().enumerate() {
        let (file, rank) = (i % 8, i / 8);
        let expected = palette[(file + rank) % 2];
        let hits = samples
            .iter()
            .filter(|p| contrast(*p, &expected) <= 48)
            .count();
        if hits >= 2 {
            ranks[rank] += 1;
            files[file] += 1;
            matches += hits;
        }
    }
    // Allow selected squares, last-move highlights and piece overlap, but
    // never extrapolate a missing row or file from a partial board.
    matches >= 192 && ranks.into_iter().chain(files).all(|n| n >= 6)
}

pub(crate) fn detect(shot: &RawBgraFrame) -> Option<Rect> {
    let (w, h) = (shot.width as usize, shot.height as usize);
    if w.min(h) < MIN_SIDE
        || shot.orig_width <= 0
        || shot.orig_height <= 0
        || w.checked_mul(h)?.checked_mul(4)? != shot.bgra.len()
    {
        return None;
    }
    // Project local color differences onto each axis. A single square edge
    // extends over the whole board, whereas most text and piece edges don't.
    let mut xs = vec![0; w];
    let mut ys = vec![0; h];
    for y in (0..h).step_by(STRIDE) {
        let row = &shot.bgra[4 * y * w..4 * (y + 1) * w];
        for x in 2..w - 1 {
            xs[x] += usize::from(contrast(&row[4 * (x - 2)..], &row[4 * (x + 1)..]) >= 72);
        }
    }
    for y in 2..h - 1 {
        let above = &shot.bgra[4 * (y - 2) * w..];
        let below = &shot.bgra[4 * (y + 1) * w..];
        for x in (0..w).step_by(STRIDE) {
            ys[y] += usize::from(contrast(&above[4 * x..], &below[4 * x..]) >= 72);
        }
    }
    let widths = spans(&xs, w.min(h))?;
    let heights = spans(&ys, w.min(h))?;
    let mut found: Option<[usize; 4]> = None;
    for &(l, r) in &widths {
        for &(t, b) in &heights {
            if (r - l).abs_diff(b - t) > 4 || !alternating(shot, (l, r), (t, b)) {
                continue;
            }
            // Antialiasing and coordinate labels can split an edge into
            // two nearby peaks. Only reject genuinely distinct boards.
            let edges = [l, t, r, b];
            if let Some(first) = found {
                if first.iter().zip(edges).any(|(a, b)| a.abs_diff(b) > 3) {
                    return None;
                }
            } else {
                found = Some(edges);
            }
        }
    }
    let [l, t, r, b] = found?;
    let scale = |p: usize, n: usize, extent: i32, origin: i32| {
        origin.checked_add(((p as i64 * extent as i64 + n as i64 / 2) / n as i64) as i32)
    };
    Some(Rect {
        left: scale(l, w, shot.orig_width, shot.orig_left)?,
        top: scale(t, h, shot.orig_height, shot.orig_top)?,
        right: scale(r, w, shot.orig_width, shot.orig_left)?,
        bottom: scale(b, h, shot.orig_height, shot.orig_top)?,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const GREEN: [[u8; 3]; 2] = [[216, 236, 240], [120, 131, 84]];
    const BROWN: [[u8; 3]; 2] = [[181, 217, 240], [99, 136, 181]];

    fn window(w: usize, h: usize) -> RawBgraFrame {
        let mut frame = RawBgraFrame {
            bgra: [28, 29, 34, 255].repeat(w * h),
            width: w as u32,
            height: h as u32,
            orig_left: 0,
            orig_top: 0,
            orig_width: w as i32,
            orig_height: h as i32,
        };
        for y in 0..44 {
            for x in 0..w {
                let value = if x % 48 < 32 && y > 18 && y < 28 {
                    220
                } else {
                    60
                };
                frame.bgra[(y * w + x) * 4..][..3].fill(value);
            }
        }
        frame
    }

    fn board(
        frame: &mut RawBgraFrame,
        l: usize,
        t: usize,
        side: usize,
        palette: [[u8; 3]; 2],
        pieces: bool,
    ) {
        for y in 0..side {
            for x in 0..side {
                let (file, rank) = (x * 8 / side, y * 8 / side);
                let (u, v) = ((x * 8 % side) * 100 / side, (y * 8 % side) * 100 / side);
                let mut color = palette[(file + rank) % 2];
                if pieces {
                    if (file, rank) == (4, 6) || (file, rank) == (4, 4) {
                        color = [98, 210, 224];
                    }
                    if !(2..6).contains(&rank) && (20..80).contains(&u) && (14..89).contains(&v) {
                        color = [if rank < 2 { 15 } else { 250 }; 3];
                    }
                    if (file == 0 && u < 18 && v < 19) || (rank == 7 && u > 82 && v > 81) {
                        color = [42; 3];
                    }
                }
                let p = ((y + t) * frame.width as usize + x + l) * 4;
                for (i, c) in color.iter().enumerate() {
                    // Simulate color variation across compressed 8px blocks.
                    frame.bgra[p + i] =
                        c.saturating_add_signed(((x / 8 + y / 8 * 3 + i) % 13) as i8 - 6);
                }
            }
        }
    }

    #[test]
    fn opening_position_and_highlights_below_browser_chrome() {
        let mut frame = window(1280, 720);
        board(&mut frame, 231, 103, 528, GREEN, true);
        let start = std::time::Instant::now();
        assert_eq!(
            detect(&frame),
            Some(Rect {
                left: 231,
                top: 103,
                right: 759,
                bottom: 631
            })
        );
        eprintln!("720p board detection took {:?}", start.elapsed());
    }

    #[test]
    fn cropped_fractional_squares_scale_to_absolute_desktop_coordinates() {
        let mut frame = window(333, 333);
        frame.orig_left = -1024;
        frame.orig_top = 15;
        frame.orig_width = 666;
        frame.orig_height = 666;
        board(&mut frame, 0, 0, 333, BROWN, false);
        let rect = detect(&frame).unwrap();
        assert!(rect.left.abs_diff(-1024) <= 2 && rect.top.abs_diff(15) <= 2);
        assert!(rect.right.abs_diff(-358) <= 2 && rect.bottom.abs_diff(681) <= 2);
    }

    #[test]
    fn rejects_blank_weak_sparse_incomplete_and_corrupt_frames() {
        let mut frame = window(640, 480);
        assert!(detect(&frame).is_none());
        board(&mut frame, 80, 60, 400, [[110; 3], [130; 3]], false);
        assert!(detect(&frame).is_none());
        board(&mut frame, 80, 60, 400, GREEN, false);
        let complete = frame.clone();
        for y in 60..460 {
            if (y - 60) % 50 >= 2 {
                for x in 80..480 {
                    if (x - 80) % 50 >= 2 {
                        frame.bgra[4 * (y * 640 + x)..][..3].fill(40);
                    }
                }
            }
        }
        assert!(detect(&frame).is_none());
        frame = complete;
        frame.bgra[4 * 410 * 640..].fill(22);
        assert!(detect(&frame).is_none());
        frame.bgra.pop();
        assert!(detect(&frame).is_none());
    }

    #[test]
    fn rejects_two_boards_in_one_window() {
        let mut frame = window(900, 520);
        board(&mut frame, 24, 70, 400, BROWN, true);
        board(&mut frame, 525, 153, 288, GREEN, false);
        assert!(detect(&frame).is_none());
    }
}
