//! Finds a blank part of the screen for text.

/// Points per sample. Small enough that thin text still shows up.
pub const CELL: i32 = 2;
/// The open notch reaches this far down. It is left out of captures, so it would look blank.
pub const NOTCH: i32 = 170;
const MARGIN: usize = (24 / CELL) as usize;
/// Clear space kept around the text.
const PAD: usize = (8 / CELL) as usize;
/// Covered detail that is too little to matter, such as a faint line. One short word is several times this.
const TRACE: i64 = 300;

/// A position in samples, and how much content the text would cover there.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Area {
    pub x: usize,
    pub y: usize,
    pub covered: i64,
}

impl Area {
    pub fn is_blank(&self) -> bool {
        self.covered <= TRACE
    }

    /// Whether moving here is worth it for text already at `now`.
    pub fn beats(&self, now: &Area) -> bool {
        !now.is_blank() && self.covered * 3 < now.covered * 2
    }
}

pub struct ScreenMap {
    cols: usize,
    rows: usize,
    /// Totals above and left of each sample, so any area costs four lookups.
    detail: Vec<i64>,
    luma: Vec<i64>,
}

impl ScreenMap {
    pub fn new(bgra: &[u8], cols: usize, rows: usize) -> Option<Self> {
        if cols == 0 || rows == 0 || bgra.len() < cols * rows * 4 {
            return None;
        }
        let luma_at = |x: usize, y: usize| {
            let p = &bgra[(y * cols + x) * 4..][..3];
            (i64::from(p[0]) + 6 * i64::from(p[1]) + 3 * i64::from(p[2])) / 10
        };
        let stride = cols + 1;
        let (mut detail, mut luma) = (vec![0; stride * (rows + 1)], vec![0; stride * (rows + 1)]);
        for y in 0..rows {
            let (mut edges, mut light) = (0, 0);
            for x in 0..cols {
                let here = luma_at(x, y);
                let across = (here - luma_at((x + 1).min(cols - 1), y)).abs();
                let down = (here - luma_at(x, (y + 1).min(rows - 1))).abs();
                // Soft gradients count as blank, and one hard edge counts no more than text.
                edges += (across + down - 8).clamp(0, 60);
                light += here;
                let at = (y + 1) * stride + x + 1;
                detail[at] = detail[at - stride] + edges;
                luma[at] = luma[at - stride] + light;
            }
        }
        Some(Self { cols, rows, detail, luma })
    }

    fn sum(&self, of: &[i64], x: usize, y: usize, w: usize, h: usize) -> i64 {
        let at = |x: usize, y: usize| of[y * (self.cols + 1) + x];
        at(x + w, y + h) - at(x, y + h) - at(x + w, y) + at(x, y)
    }

    /// What text of this size would cover at a position. `None` if it doesn't fit on the screen.
    pub fn at(&self, x: usize, y: usize, w: usize, h: usize) -> Option<Area> {
        if x + w > self.cols || y + h > self.rows {
            return None;
        }
        let (left, top) = (x.saturating_sub(PAD), y.saturating_sub(PAD));
        let (right, bottom) = ((x + w + PAD).min(self.cols), (y + h + PAD).min(self.rows));
        Some(Area { x, y, covered: self.sum(&self.detail, left, top, right - left, bottom - top) })
    }

    /// The position covering the least, preferring the upper middle between equally good ones.
    pub fn best(&self, w: usize, h: usize) -> Option<Area> {
        let top = NOTCH as usize / CELL as usize;
        if self.cols < w + MARGIN * 2 || self.rows < h + MARGIN + top {
            return None;
        }
        let ideal = ((self.cols - w) as f32 / 2., (self.rows - h) as f32 / 3.);
        (top..=self.rows - h - MARGIN).step_by(3)
            .flat_map(|y| (MARGIN..=self.cols - w - MARGIN).step_by(3).map(move |x| (x, y)))
            .filter_map(|(x, y)| self.at(x, y, w, h))
            .min_by_key(|a| {
                let off = (a.x as f32 - ideal.0).abs() / self.cols as f32 + (a.y as f32 - ideal.1).abs() / self.rows as f32;
                (a.covered.max(TRACE), (off * 1000.) as i64)
            })
    }

    /// Average brightness from 0 to 255.
    pub fn brightness(&self, area: Area, w: usize, h: usize) -> i64 {
        self.sum(&self.luma, area.x, area.y, w, h) / (w * h).max(1) as i64
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const COLS: usize = 400;
    const ROWS: usize = 300;

    /// A plain screen with text-like marks wherever `text` is true.
    fn screen(base: u8, ink: u8, text: impl Fn(usize, usize) -> bool) -> ScreenMap {
        let mut bgra = vec![base; COLS * ROWS * 4];
        for y in 0..ROWS {
            for x in 0..COLS {
                if text(x, y) && x % 3 == 0 && y % 8 < 4 { bgra[(y * COLS + x) * 4..][..3].fill(ink); }
            }
        }
        ScreenMap::new(&bgra, COLS, ROWS).unwrap()
    }

    #[test]
    fn a_plain_screen_uses_the_upper_middle() {
        let map = screen(20, 0, |_, _| false);
        let area = map.best(100, 40).unwrap();
        assert!(area.is_blank() && area.x.abs_diff(150) <= 3, "{area:?}");
        assert_eq!(map.brightness(area, 100, 40), 20);
        assert!(map.best(390, 40).is_none() && map.at(350, 0, 100, 40).is_none());
        assert!(ScreenMap::new(&[0; 10], COLS, ROWS).is_none());
    }

    #[test]
    fn text_goes_in_a_page_margin_and_never_over_faint_or_sparse_text() {
        // Low contrast text everywhere except a margin on the right.
        let map = screen(20, 60, |x, _| x < 270);
        let area = map.best(100, 60).unwrap();
        assert!(area.is_blank() && area.x >= 270, "{area:?}");
        // One line in an otherwise blank page is avoided too, although the average is low.
        let map = screen(255, 90, |x, y| (100..300).contains(&x) && (104..108).contains(&y));
        let area = map.best(120, 60).unwrap();
        assert!(area.is_blank() && (area.y > 108 || area.y + 60 < 104), "{area:?}");
    }

    #[test]
    fn it_moves_only_when_text_is_covered_and_another_place_is_clearly_better() {
        let map = screen(20, 200, |x, _| x < 200);
        let (on_text, best) = (map.at(40, 120, 100, 40).unwrap(), map.best(100, 40).unwrap());
        assert!(best.beats(&on_text) && !on_text.beats(&best));
        let blank = map.at(260, 200, 100, 40).unwrap();
        assert!(!best.beats(&blank), "a blank place is kept");
        // Text everywhere: every place is as bad, so it doesn't wander.
        let map = screen(20, 200, |_, _| true);
        assert!(!map.best(100, 40).unwrap().beats(&map.at(40, 120, 100, 40).unwrap()));
    }
}
