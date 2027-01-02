//! Local falling-block observations for an explicitly requested, focused game.
//! The caller owns focus checks, key delivery, cancellation and the idle timeout.
//! A single picture, even a perfect grid with four colored squares, cannot start play.

use buadive_cursor::RawBgraFrame;

const W: usize = 10;
const H: usize = 20;
const MIN_CELL: usize = 8;
type Pile = [u16; H];
type Shape = [(usize, usize); 4];
type Color = [u8; 3];

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Step {
    Missing,
    Waiting,
    Keys(Vec<&'static str>),
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Grid {
    x: usize,
    y: usize,
    width: usize,
    height: usize,
}

#[derive(Clone, Copy)]
struct Board {
    grid: Grid,
    shape: Shape,
    x: usize,
    y: usize,
    color: Color,
    pile: Pile,
}

#[derive(Default)]
enum Await {
    #[default]
    Gravity,
    Shift(usize),
    Rotation,
    Spawn(Pile),
}

#[derive(Default)]
pub(crate) struct Controller {
    last: Option<Board>,
    expected: Await,
    partial_shift: Option<usize>,
    extent: (u32, u32, i32, i32, i32, i32),
}

impl Controller {
    /// Return one short batch. Never repeat an unacknowledged batch on a timer.
    pub(crate) fn observe(&mut self, frame: &RawBgraFrame) -> Step {
        // The next falling piece moves inside the same well. Check all grid
        // separators, cell colours and the pile again, without scanning the
        // browser chrome for a new well on every frame.
        let extent = (
            frame.width,
            frame.height,
            frame.orig_left,
            frame.orig_top,
            frame.orig_width,
            frame.orig_height,
        );
        if extent != self.extent {
            *self = Self {
                extent,
                ..Self::default()
            };
        }
        let cached = self
            .last
            .filter(|_| frame.bgra.len() == frame.width as usize * frame.height as usize * 4)
            .and_then(|b| b.grid.read(frame));
        let Some(now) = cached.or_else(|| detect(frame)) else {
            // A clear animation can briefly obscure the grid or hide the new piece.
            if matches!(self.expected, Await::Spawn(_)) {
                return Step::Waiting;
            }
            *self = Self::default();
            return Step::Missing;
        };
        let Some(old) = self.last else {
            self.last = Some(now);
            return Step::Waiting;
        };
        if !old.grid.matches(now.grid) {
            self.last = Some(now);
            self.expected = Await::Gravity;
            return Step::Waiting;
        }
        let same_piece = old.pile == now.pile && contrast(old.color, now.color) <= 48;
        let falling = now.y >= old.y && now.y - old.y <= 4;
        let ready = match self.expected {
            Await::Gravity => {
                same_piece && falling && now.y > old.y && old.x == now.x && old.shape == now.shape
            }
            Await::Shift(x) => {
                // A compositor can drop one key of a burst. Require two frames
                // showing the same partial displacement before planning the
                // remaining distance. Never resend on an unchanged board.
                let partial = same_piece
                    && falling
                    && old.shape == now.shape
                    && now.x > old.x.min(x)
                    && now.x < old.x.max(x);
                let stable = partial && self.partial_shift == Some(now.x);
                self.partial_shift = partial.then_some(now.x);
                same_piece && falling && old.shape == now.shape && (now.x == x || stable)
            }
            // Rotation pivots vary. Trust the observed bounds for the next move.
            Await::Rotation => {
                same_piece
                    && old.x.abs_diff(now.x) <= 2
                    && old.y.abs_diff(now.y) <= 3
                    && rotate(old.shape) == now.shape
            }
            Await::Spawn(pile) => now.pile == pile && now.pile != old.pile && now.y <= 3,
        };
        if !ready {
            if matches!(self.expected, Await::Gravity) {
                self.last = Some(now);
            }
            return Step::Waiting;
        }
        self.partial_shift = None;
        self.last = Some(now);
        let target = placement(&now);
        if target.rotate {
            self.expected = Await::Rotation;
            return Step::Keys(vec!["up"]);
        }
        if now.x != target.x {
            let count = now.x.abs_diff(target.x).min(4);
            let left = target.x < now.x;
            self.expected = Await::Shift(if left { now.x - count } else { now.x + count });
            return Step::Keys(vec![if left { "left" } else { "right" }; count]);
        }
        self.expected = Await::Spawn(target.pile);
        Step::Keys(vec!["space"])
    }
}

fn contrast(a: Color, b: Color) -> u16 {
    a[0].abs_diff(b[0]) as u16 + a[1].abs_diff(b[1]) as u16 + a[2].abs_diff(b[2]) as u16
}

fn pixel(f: &RawBgraFrame, x: usize, y: usize) -> Color {
    let i = (y * f.width as usize + x) * 4;
    [f.bgra[i], f.bgra[i + 1], f.bgra[i + 2]]
}

// A faint grid stroke has similar pixels on both sides. A one-way edge on a
// window, text, block bevel or scrollbar is much weaker under this test.
fn stroke(a: Color, b: Color, c: Color) -> bool {
    let ab = contrast(a, b);
    ab >= 12 && contrast(b, c) >= 12 && contrast(a, c) < ab.min(36)
}

const STRIDE: usize = 4;

/// Fit periodic interior separators. The lower part of a well can be obscured
/// by the pile, so estimate vertical pitch from the upper half.
fn spans(votes: &[usize], cells: usize, across: usize) -> Option<Vec<(usize, usize)>> {
    let mut peaks = Vec::new();
    for i in 2..votes.len() - 2 {
        let v = votes[i];
        if v >= across * MIN_CELL / (3 * STRIDE)
            && votes[i - 2..i].iter().all(|&x| x < v)
            && votes[i + 1..=i + 2].iter().all(|&x| x <= v)
        {
            peaks.push(i);
        }
    }
    let mut result = Vec::new();
    let intervals = (cells - 2).min(10);
    for (i, &first) in peaks.iter().enumerate() {
        for &last in &peaks[i + 1..] {
            let gap = last - first;
            if gap < intervals * MIN_CELL {
                continue;
            }
            let pitch = (gap + intervals / 2) / intervals;
            if pitch > first + 1 || pitch * cells > votes.len() + cells {
                break;
            }
            let start = first.saturating_sub(pitch);
            let extent = (gap * cells + intervals / 2) / intervals;
            if start + extent > votes.len() + 2 {
                break;
            }
            let needed = pitch * across / (3 * STRIDE);
            let mut matched = 0;
            for n in 1..cells {
                let center = start + (extent * n + cells / 2) / cells;
                if votes[center - 2..=center + 2].iter().any(|&v| v >= needed) {
                    matched += 1;
                }
            }
            if matched >= (cells - 1) * 3 / 4 {
                result.push((start, extent.min(votes.len() - start)));
                if result.len() > 64 {
                    return None; // Dense repeating patterns are ambiguous.
                }
            }
        }
    }
    Some(result)
}

fn detect(frame: &RawBgraFrame) -> Option<Board> {
    let (w, h) = (frame.width as usize, frame.height as usize);
    if w < W * MIN_CELL || h < H * MIN_CELL || w.checked_mul(h)?.checked_mul(4)? != frame.bgra.len()
    {
        return None;
    }
    let mut xs = vec![0; w];
    let mut ys = vec![0; h];
    for y in (0..h).step_by(STRIDE) {
        for x in 2..w - 2 {
            xs[x] += stroke(
                pixel(frame, x - 2, y),
                pixel(frame, x, y),
                pixel(frame, x + 2, y),
            ) as usize;
        }
    }
    for y in 2..h - 2 {
        for x in (0..w).step_by(STRIDE) {
            ys[y] += stroke(
                pixel(frame, x, y - 2),
                pixel(frame, x, y),
                pixel(frame, x, y + 2),
            ) as usize;
        }
    }
    let widths = spans(&xs, W, H)?;
    let heights = spans(&ys, H, W)?;
    let mut result: Option<Board> = None;
    for &(x, width) in &widths {
        for &(y, height) in &heights {
            if height.abs_diff(2 * width) > 5 {
                continue;
            }
            let grid = Grid {
                x,
                y,
                width,
                height,
            };
            if let Some(board) = grid.read(frame) {
                if result.is_some_and(|other| !grid.matches(other.grid)) {
                    return None;
                }
                result = Some(board);
            }
        }
    }
    result
}

fn median<const N: usize>(colors: [Color; N]) -> Color {
    [0, 1, 2].map(|i| *colors.map(|color| color[i]).select_nth_unstable(N / 2).1)
}

impl Grid {
    fn matches(self, other: Self) -> bool {
        self.x.abs_diff(other.x) <= 2
            && self.y.abs_diff(other.y) <= 2
            && self.width.abs_diff(other.width) <= 3
            && self.height.abs_diff(other.height) <= 3
    }

    fn read(self, frame: &RawBgraFrame) -> Option<Board> {
        let cx = |col: usize, q: usize| self.x + (4 * col + q) * self.width / (4 * W);
        let cy = |row: usize, q: usize| self.y + (4 * row + q) * self.height / (4 * H);
        // A projected X peak and Y peak can come from unrelated controls.
        // Confirm their intersections inside this region, and require the grid
        // to terminate rather than continue into a spreadsheet or wallpaper.
        let vertical = |y| {
            (1..W)
                .filter(|&i| {
                    let x = cx(i, 0);
                    (x - 1..=x + 1).any(|p| {
                        stroke(
                            pixel(frame, p - 2, y),
                            pixel(frame, p, y),
                            pixel(frame, p + 2, y),
                        )
                    })
                })
                .count()
                >= 5
        };
        let horizontal = |x| {
            (1..H)
                .filter(|&i| {
                    let y = cy(i, 0);
                    (y - 1..=y + 1).any(|p| {
                        stroke(
                            pixel(frame, x, p - 2),
                            pixel(frame, x, p),
                            pixel(frame, x, p + 2),
                        )
                    })
                })
                .count()
                >= 9
        };
        let half = self.width / (2 * W);
        if (0..H).filter(|&row| vertical(cy(row, 2))).count() < 9
            || (0..W).filter(|&col| horizontal(cx(col, 2))).count() < 6
            || self.y.checked_sub(half).is_some_and(vertical)
            || self.x.checked_sub(half).is_some_and(horizontal)
            || (self.y + self.height + half < frame.height as usize
                && vertical(self.y + self.height + half))
            || (self.x + self.width + half < frame.width as usize
                && horizontal(self.x + self.width + half))
        {
            return None;
        }

        let background = median::<60>(std::array::from_fn(|i| {
            pixel(frame, cx(i % W, 2), cy(i / W, 2))
        }));
        let mut pile = [0; H];
        let mut guide = [0u16; H];
        let mut shape = [(0, 0); 4];
        let mut count = 0;
        let mut color = [0; 3];
        for (row, cells) in pile.iter_mut().enumerate() {
            for col in 0..W {
                let samples: [Color; 9] =
                    std::array::from_fn(|i| pixel(frame, cx(col, 1 + i % 3), cy(row, 1 + i / 3)));
                let fill = median(samples);
                if samples.iter().filter(|&&c| contrast(c, fill) <= 72).count() < 7 {
                    return None; // text, popup, partial animation
                }
                if contrast(fill, background) <= 84 {
                    continue; // Empty cell or a faint landing guide.
                }
                if count < 4 {
                    if count == 0 {
                        color = fill;
                    }
                    if contrast(fill, color) > 48 || contrast(fill, background) < 140 {
                        return None;
                    }
                    shape[count] = (col, row);
                    count += 1;
                } else {
                    *cells |= 1 << col;
                    // A translucent copy of the active color is only a potential guide.
                    let strength = i32::from(contrast(fill, background));
                    let full = i32::from(contrast(color, background));
                    if strength * 2 <= full
                        && (0..3).all(|c| {
                            let bg = i32::from(background[c]);
                            ((i32::from(fill[c]) - bg) * full
                                - (i32::from(color[c]) - bg) * strength)
                                .abs()
                                <= 14 * full
                        })
                    {
                        guide[row] |= 1 << col;
                    }
                }
            }
        }
        if count != 4 || !connected(shape) {
            return None;
        }
        let bottom = shape[3].1;
        let (x, y) = normalize(&mut shape);
        // Only discount a guide when all four cells coincide with the exact
        // landing location, including support beneath the projected piece.
        if guide.iter().map(|row| row.count_ones()).sum::<u32>() == 4 {
            let uncovered = std::array::from_fn(|i| pile[i] & !guide[i]);
            if let Some(drop) = landing(&uncovered, shape, x, y)
                && shape
                    .iter()
                    .all(|&(i, j)| guide[drop + j] & (1 << (x + i)) != 0)
            {
                pile = uncovered;
            }
        }
        let highest = pile.iter().position(|&bits| bits != 0).unwrap_or(H);
        if bottom + 1 >= highest || pile[highest..].contains(&0) || pile.contains(&((1 << W) - 1)) {
            return None;
        }
        Some(Board {
            grid: self,
            shape,
            x,
            y,
            color,
            pile,
        })
    }
}

fn connected(shape: Shape) -> bool {
    let mut seen = [true, false, false, false];
    for _ in 0..3 {
        for (i, &(x, y)) in shape.iter().enumerate() {
            seen[i] |= shape
                .iter()
                .enumerate()
                .any(|(j, &(a, b))| seen[j] && x.abs_diff(a) + y.abs_diff(b) == 1);
        }
    }
    seen.into_iter().all(|s| s)
}

fn normalize(shape: &mut Shape) -> (usize, usize) {
    let x = shape.iter().map(|p| p.0).min().unwrap();
    let y = shape.iter().map(|p| p.1).min().unwrap();
    for p in shape.iter_mut() {
        p.0 -= x;
        p.1 -= y;
    }
    shape.sort_unstable_by_key(|&(x, y)| (y, x));
    (x, y)
}

fn rotate(mut shape: Shape) -> Shape {
    shape = shape.map(|(x, y)| (3 - y, x));
    normalize(&mut shape);
    shape
}

struct Placement {
    score: i32,
    x: usize,
    rotate: bool,
    pile: Pile,
}

fn landing(pile: &Pile, shape: Shape, x: usize, mut y: usize) -> Option<usize> {
    let fits = |y: usize| {
        shape
            .iter()
            .all(|&(i, j)| y + j < H && pile[y + j] & (1 << (x + i)) == 0)
    };
    if !fits(y) {
        return None;
    }
    while fits(y + 1) {
        y += 1;
    }
    Some(y)
}

fn placement(board: &Board) -> Placement {
    let mut best = Placement {
        score: i32::MIN,
        x: board.x,
        rotate: false,
        pile: board.pile,
    };
    let mut shape = board.shape;
    for turns in 0..4 {
        let width = 1 + shape.iter().map(|p| p.0).max().unwrap();
        for x in 0..=W - width {
            let Some(y) = landing(&board.pile, shape, x, board.y) else {
                continue;
            };
            let mut pile = board.pile;
            for (i, j) in shape {
                pile[y + j] |= 1 << (x + i);
            }
            let mut lines = 0;
            for row in (0..H).rev() {
                if pile[row] == (1 << W) - 1 {
                    lines += 1;
                } else {
                    pile[row + lines] = pile[row];
                }
            }
            pile[..lines].fill(0);
            let score = lines as i32 * 120 - cost(&pile) - x.abs_diff(board.x) as i32 - turns * 2;
            if score > best.score {
                best = Placement {
                    score,
                    x,
                    rotate: turns != 0,
                    pile,
                };
            }
        }
        shape = rotate(shape);
        if shape == board.shape {
            break;
        }
    }
    best
}

fn cost(pile: &Pile) -> i32 {
    let mut heights = [0; W];
    let mut holes = 0;
    let mut covered = 0u16;
    for (y, &row) in pile.iter().enumerate() {
        holes += (covered & !row).count_ones() as i32;
        for (x, h) in heights.iter_mut().enumerate() {
            if row & !covered & (1 << x) != 0 {
                *h = (H - y) as i32;
            }
        }
        covered |= row;
    }
    let roughness: i32 = heights.windows(2).map(|p| (p[0] - p[1]).abs()).sum();
    holes * 150
        + roughness * 10
        + heights.iter().sum::<i32>() * 5
        + heights.iter().max().unwrap() * 20
}

#[cfg(test)]
mod tests {
    use super::*;

    const SQUARE: Shape = [(0, 0), (1, 0), (0, 1), (1, 1)];
    const BAR: Shape = [(0, 0), (1, 0), (2, 0), (3, 0)];
    const FIELD: Grid = Grid {
        x: 83,
        y: 29,
        width: 160,
        height: 320,
    };

    fn blank(width: u32, height: u32) -> RawBgraFrame {
        RawBgraFrame {
            bgra: [34, 30, 26, 255].repeat((width * height) as usize),
            width,
            height,
            orig_left: -900,
            orig_top: 11,
            orig_width: 2 * width as i32,
            orig_height: 2 * height as i32,
        }
    }

    // Synthetic color samples and faint lines only, with no UI or assets.
    fn paint(frame: &mut RawBgraFrame, grid: Grid, piece: Shape, x: usize, y: usize, pile: Pile) {
        for dy in 0..grid.height {
            let row = dy * H / grid.height;
            for dx in 0..grid.width {
                let col = dx * W / grid.width;
                let p = if dx * W % grid.width < W || dy * H % grid.height < H {
                    [39, 36, 34]
                } else if piece.iter().any(|&(a, b)| a + x == col && b + y == row) {
                    [47, 159, 251]
                } else if pile[row] & (1 << col) != 0 {
                    [204, 148, 42]
                } else {
                    [24, 21, 19]
                };
                let offset = ((grid.y + dy) * frame.width as usize + grid.x + dx) * 4;
                frame.bgra[offset..offset + 3].copy_from_slice(&p);
            }
        }
    }

    fn frame(piece: Shape, x: usize, y: usize, pile: Pile) -> RawBgraFrame {
        let mut f = blank(420, 400);
        paint(&mut f, FIELD, piece, x, y, pile);
        f
    }

    #[test]
    fn tracking_cannot_reuse_position_after_window_moves() {
        let mut c = Controller::default();
        assert_eq!(c.observe(&frame(SQUARE, 4, 1, [0; H])), Step::Waiting);
        let mut moved = frame(SQUARE, 4, 2, [0; H]);
        moved.orig_top += 50;
        assert_eq!(c.observe(&moved), Step::Waiting);
        moved.bgra.truncate(1);
        assert_eq!(c.observe(&moved), Step::Missing);
    }

    #[test]
    fn partial_burst_only_sends_the_missing_distance_after_confirmation() {
        let mut c = Controller::default();
        c.observe(&frame(SQUARE, 4, 1, [0; H]));
        assert_eq!(
            c.observe(&frame(SQUARE, 4, 2, [0; H])),
            Step::Keys(vec!["left"; 4])
        );
        let short = frame(SQUARE, 1, 2, [0; H]);
        assert_eq!(c.observe(&short), Step::Waiting);
        assert_eq!(c.observe(&short), Step::Keys(vec!["left"]));
        assert_eq!(c.observe(&short), Step::Waiting);
        assert_eq!(c.observe(&short), Step::Waiting);
        assert_eq!(
            c.observe(&frame(SQUARE, 0, 2, [0; H])),
            Step::Keys(vec!["space"])
        );
    }

    #[test]
    fn moving_board_latency() {
        let grid = Grid {
            x: 445,
            y: 63,
            width: 237,
            height: 474,
        };
        let mut start = blank(1280, 720);
        let mut falling = blank(1280, 720);
        paint(&mut start, grid, SQUARE, 4, 2, [0; H]);
        paint(&mut falling, grid, SQUARE, 4, 3, [0; H]);
        let mut full = vec![];
        let mut tracked = vec![];
        for _ in 0..if cfg!(debug_assertions) { 2 } else { 60 } {
            let mut c = Controller::default();
            assert_eq!(c.observe(&start), Step::Waiting);
            let instant = std::time::Instant::now();
            let board = detect(std::hint::black_box(&falling)).unwrap();
            std::hint::black_box(placement(&board));
            full.push(instant.elapsed());
            let instant = std::time::Instant::now();
            let step = c.observe(std::hint::black_box(&falling));
            tracked.push(instant.elapsed());
            assert_eq!(step, Step::Keys(vec!["left"; 4]));
        }
        for (label, samples) in [("full", &mut full), ("tracked", &mut tracked)] {
            samples.sort();
            println!(
                "{label} n={} p50={:?} p90={:?}",
                samples.len(),
                samples[samples.len() / 2],
                samples[samples.len() * 9 / 10]
            );
        }
    }

    #[test]
    fn requires_gravity_and_acknowledgement_before_each_action() {
        let mut controller = Controller::default();
        let start = frame(SQUARE, 4, 1, [0; H]);
        let falling = frame(SQUARE, 4, 2, [0; H]);
        assert_eq!(controller.observe(&start), Step::Waiting);
        assert_eq!(controller.observe(&start), Step::Waiting);
        assert_eq!(controller.observe(&falling), Step::Keys(vec!["left"; 4]));
        assert_eq!(controller.observe(&falling), Step::Waiting);
        assert_eq!(
            controller.observe(&frame(SQUARE, 3, 2, [0; H])),
            Step::Waiting
        );
        let ready = frame(SQUARE, 0, 2, [0; H]);
        assert_eq!(controller.observe(&ready), Step::Keys(vec!["space"]));
        assert_eq!(controller.observe(&ready), Step::Waiting);
        assert_eq!(controller.observe(&blank(420, 400)), Step::Waiting);
        let mut pile = [0; H];
        pile[18..].fill(3);
        let next = frame(BAR, 3, 0, pile);
        assert!(matches!(controller.observe(&next), Step::Keys(_)));
        assert_eq!(controller.observe(&next), Step::Waiting);
    }

    #[test]
    fn rotates_and_observes_before_filling_a_four_deep_gap() {
        let mut pile = [0; H];
        pile[16..].fill(0b11_1111_1110);
        let mut controller = Controller::default();
        assert_eq!(controller.observe(&frame(BAR, 3, 1, pile)), Step::Waiting);
        assert_eq!(
            controller.observe(&frame(BAR, 3, 2, pile)),
            Step::Keys(vec!["up"])
        );
        let vertical = rotate(BAR);
        assert_eq!(
            controller.observe(&frame(vertical, 5, 1, pile)),
            Step::Keys(vec!["left"; 4])
        );
        assert_eq!(
            controller.observe(&frame(vertical, 1, 1, pile)),
            Step::Keys(vec!["left"])
        );
        assert_eq!(
            controller.observe(&frame(vertical, 0, 1, pile)),
            Step::Keys(vec!["space"])
        );
        assert!(matches!(controller.expected, Await::Spawn(p) if p == [0; H]));
    }

    #[test]
    fn reads_fractional_pitches_and_offset_grids() {
        let mut f = blank(1280, 720);
        for width in [80, 115, 160, 237, 310] {
            let grid = Grid {
                x: 445,
                y: 63,
                width,
                height: 2 * width,
            };
            paint(&mut f, grid, SQUARE, 3, 4, [0; H]);
            let board = detect(&f).unwrap_or_else(|| panic!("width {width}"));
            assert!(board.grid.matches(grid));
            assert_eq!((board.x, board.y, board.shape), (3, 4, SQUARE));
            f = blank(1280, 720);
        }
    }

    #[test]
    fn a_landing_guide_is_ignored_only_when_supported_and_aligned() {
        let mut pile = [0; H];
        pile[18..].fill(0b11_0000);
        let mut f = frame(SQUARE, 4, 2, pile);
        for p in f.bgra.chunks_exact_mut(4) {
            if p[..3] == [204, 148, 42] {
                p[..3].copy_from_slice(&[32, 67, 96]);
            }
        }
        assert_eq!(detect(&f).unwrap().pile, [0; H]);
        let mut offset = frame(SQUARE, 3, 2, pile);
        for p in offset.bgra.chunks_exact_mut(4) {
            if p[..3] == [204, 148, 42] {
                p[..3].copy_from_slice(&[32, 67, 96]);
            }
        }
        assert_eq!(detect(&offset).unwrap().pile, pile);
    }

    #[test]
    fn static_overlays_and_unacknowledged_keys_do_not_repeat() {
        let mut c = Controller::default();
        let mut f = frame(SQUARE, 0, 3, [0; H]);
        assert_eq!(c.observe(&frame(SQUARE, 0, 2, [0; H])), Step::Waiting);
        assert_eq!(c.observe(&f), Step::Keys(vec!["space"]));
        for y in 142..220 {
            for x in 77..252 {
                let i = (f.width as usize * y + x) * 4;
                f.bgra[i..i + 3].fill(105);
            }
        }
        for _ in 0..3 {
            assert_eq!(c.observe(&f), Step::Waiting);
        }
    }

    #[test]
    fn rejects_static_unrelated_ambiguous_and_corrupt_frames() {
        let mut f = blank(420, 400);
        assert!(detect(&f).is_none());
        paint(
            &mut f,
            FIELD,
            [(0, 0), (1, 0), (3, 0), (4, 0)],
            2,
            4,
            [0; H],
        );
        assert!(detect(&f).is_none());
        paint(&mut f, FIELD, SQUARE, 2, 2, [0; H]);
        paint(&mut f, Grid { x: 251, ..FIELD }, BAR, 2, 2, [0; H]);
        assert!(detect(&f).is_none());
        f.bgra.truncate(1);
        assert!(detect(&f).is_none());
    }
}
