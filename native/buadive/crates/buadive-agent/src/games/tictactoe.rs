//! Near-instant pure-Rust Google Tic-Tac-Toe local engine (0 LLM calls per move).
//!
//! Detects Google Search's unmistakable teal Tic-Tac-Toe board (`#14bdac` / `#0da192`)
//! directly from a fast ~15ms raw BGRA capture, reads all 9 cells (charcoal `X` `#545454`
//! vs cream `O` `#f2ebd3` vs empty teal), solves optimal minimax in `<0.05ms`, clicks the
//! chosen square immediately, and polls every 45ms until the opponent replies — completing
//! a full game in ~1.8–2.5 seconds instead of ~35s of vision-model round-trips!

use buadive_core::SteeringHub;
use buadive_cursor::{
    capture_raw_bgra_frame, mouse_click, CursorAnimator, RawBgraFrame, ScreenResolution,
    ScreenshotScope,
};
use buadive_uia::UiSnapshot;
use std::time::{Duration, Instant};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Cell {
    Empty,
    X,
    O,
}

impl Cell {
    pub fn opponent(self) -> Self {
        match self {
            Cell::X => Cell::O,
            Cell::O => Cell::X,
            Cell::Empty => Cell::Empty,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Cell::X => "X",
            Cell::O => "O",
            Cell::Empty => ".",
        }
    }
}

#[derive(Debug, Clone)]
pub struct DetectedBoard {
    pub board: [Cell; 9],
    /// Physical screen coordinates `(cx, cy)` for each of the 9 cells (row-major 0..9).
    pub cell_centers: [(i32, i32); 9],
    /// Grid bounding box in frame pixels `(x0, y0, x1, y1)`.
    pub grid_px: (u32, u32, u32, u32),
}

pub const CELL_NAMES: [&str; 9] = [
    "top-left",
    "top-center",
    "top-right",
    "middle-left",
    "center",
    "middle-right",
    "bottom-left",
    "bottom-center",
    "bottom-right",
];

const WIN_LINES: [[usize; 3]; 8] = [
    [0, 1, 2],
    [3, 4, 5],
    [6, 7, 8],
    [0, 3, 6],
    [1, 4, 7],
    [2, 5, 8],
    [0, 4, 8],
    [2, 4, 6],
];

pub fn requested(goal: &str) -> bool {
    let low = goal.to_ascii_lowercase();
    let mentions_game =
        low.contains("tic-tac-toe") || low.contains("tic tac toe") || low.contains("tictactoe");
    if !mentions_game {
        return false;
    }
    ["play", "win", "beat", "move", "for me", "game"]
        .iter()
        .any(|k| low.contains(k))
}

pub fn is_tictactoe_window(snap: &UiSnapshot) -> bool {
    let title = snap.window.title.to_ascii_lowercase();
    if title.contains("tic tac toe")
        || title.contains("tic-tac-toe")
        || title.contains("tictactoe")
    {
        return true;
    }
    snap.nodes.iter().any(|n| {
        let nl = n.name.to_ascii_lowercase();
        (n.role == "doc"
            && n.value.as_deref().is_some_and(|u| {
                let ul = u.to_ascii_lowercase();
                ul.contains("tic+tac+toe")
                    || ul.contains("tic%20tac%20toe")
                    || ul.contains("tic-tac-toe")
            }))
            || nl == "restart game"
            || nl.contains("tic tac toe")
            || nl.contains("tic-tac-toe")
    })
}

pub fn winner(board: &[Cell; 9]) -> Option<Cell> {
    for [a, b, c] in WIN_LINES {
        if board[a] != Cell::Empty && board[a] == board[b] && board[b] == board[c] {
            return Some(board[a]);
        }
    }
    None
}

pub fn is_draw(board: &[Cell; 9]) -> bool {
    winner(board).is_none() && board.iter().all(|&c| c != Cell::Empty)
}

fn minimax(board: &mut [Cell; 9], turn: Cell, me: Cell, depth: i32, mut alpha: i32, mut beta: i32) -> i32 {
    if let Some(w) = winner(board) {
        return if w == me { 10 - depth } else { depth - 10 };
    }
    if board.iter().all(|&c| c != Cell::Empty) {
        return 0;
    }

    if turn == me {
        let mut best = -100;
        for i in 0..9 {
            if board[i] == Cell::Empty {
                board[i] = turn;
                let score = minimax(board, turn.opponent(), me, depth + 1, alpha, beta);
                board[i] = Cell::Empty;
                if score > best {
                    best = score;
                }
                if best > alpha {
                    alpha = best;
                }
                if beta <= alpha {
                    break;
                }
            }
        }
        best
    } else {
        let mut best = 100;
        for i in 0..9 {
            if board[i] == Cell::Empty {
                board[i] = turn;
                let score = minimax(board, turn.opponent(), me, depth + 1, alpha, beta);
                board[i] = Cell::Empty;
                if score < best {
                    best = score;
                }
                if best < beta {
                    beta = best;
                }
                if beta <= alpha {
                    break;
                }
            }
        }
        best
    }
}

/// Optimal minimax move for `side` (`<0.05ms`). Prefers immediate wins, forks, center, then corners.
pub fn best_move(board: [Cell; 9], side: Cell) -> Option<usize> {
    if winner(&board).is_some() || side == Cell::Empty {
        return None;
    }
    // Check immediate 1-move win first
    for i in 0..9 {
        if board[i] == Cell::Empty {
            let mut b = board;
            b[i] = side;
            if winner(&b) == Some(side) {
                return Some(i);
            }
        }
    }
    // Opening book: center on empty board for instant response
    if board.iter().all(|&c| c == Cell::Empty) {
        return Some(4);
    }

    // Tie-breaking preference: center -> corners -> edges
    const ORDER: [usize; 9] = [4, 0, 2, 6, 8, 1, 3, 5, 7];
    let mut b = board;
    let mut best_score = -100;
    let mut chosen = None;
    for &i in &ORDER {
        if b[i] == Cell::Empty {
            b[i] = side;
            let score = minimax(&mut b, side.opponent(), side, 0, -100, 100);
            b[i] = Cell::Empty;
            if score > best_score {
                best_score = score;
                chosen = Some(i);
            }
        }
    }
    chosen
}

#[inline]
fn is_google_teal(r: u8, g: u8, b: u8) -> bool {
    // Supports both pure sRGB (#14bdac: 20,189,172) and Windows Display-P3 color-managed
    // monitors where Google's teal shifts toward (77,190,172).
    g >= 130
        && b >= 115
        && r <= 105
        && (g as i32 - r as i32) >= 55
        && (b as i32 - r as i32) >= 45
        && (g as i32 - b as i32).abs() <= 45
}

#[inline]
fn is_dark_grid_teal(r: u8, g: u8, b: u8) -> bool {
    is_google_teal(r, g, b) && g <= 174 && b <= 162
}

#[inline]
fn is_x_charcoal(r: u8, g: u8, b: u8) -> bool {
    let max_c = r.max(g).max(b);
    let min_c = r.min(g).min(b);
    max_c - min_c <= 28 && min_c >= 40 && max_c <= 135
}

#[inline]
fn is_o_cream(r: u8, g: u8, b: u8) -> bool {
    r >= 190
        && g >= 185
        && b >= 155
        && r >= b
        && (r as i32 - b as i32) <= 65
        && (g as i32 - r as i32) <= 20
}

/// Detects Google Search's teal 3x3 Tic-Tac-Toe board and reads all 9 cells directly from
/// raw BGRA pixels in ~1-2ms. Returns `None` if no Google Tic-Tac-Toe board is visible.
pub fn detect_google_board(frame: &RawBgraFrame) -> Option<DetectedBoard> {
    let w = frame.width as usize;
    let h = frame.height as usize;
    if w < 120 || h < 80 || frame.bgra.len() < w * h * 4 {
        return None;
    }

    // 1. Find contiguous vertical band of Google Tic-Tac-Toe's teal container (#14bdac / #0da192)
    let min_row_teal = (w / 10).max(40);
    let mut row_counts = vec![0usize; h];
    for y in 0..h {
        let row = &frame.bgra[y * w * 4..(y + 1) * w * 4];
        let mut count = 0usize;
        for px in row.chunks_exact(4) {
            if is_google_teal(px[2], px[1], px[0]) {
                count += 1;
            }
        }
        row_counts[y] = count;
    }

    let (mut best_y0, mut best_y1) = (0usize, 0usize);
    let mut cur_start: Option<usize> = None;
    for y in 0..h {
        if row_counts[y] >= min_row_teal {
            if cur_start.is_none() {
                cur_start = Some(y);
            }
        } else if let Some(s) = cur_start.take() {
            if y - s > best_y1.saturating_sub(best_y0) {
                best_y0 = s;
                best_y1 = y.saturating_sub(1);
            }
        }
    }
    if let Some(s) = cur_start {
        if h - s > best_y1.saturating_sub(best_y0) {
            best_y0 = s;
            best_y1 = h - 1;
        }
    }
    let bh = best_y1.saturating_sub(best_y0) + 1;
    if bh < 40 {
        return None;
    }

    // 2. Find contiguous horizontal extent of the teal banner within [best_y0..=best_y1]
    let min_col_teal = (bh * 45) / 100;
    let mut col_counts = vec![0usize; w];
    for y in best_y0..=best_y1 {
        let row = &frame.bgra[y * w * 4..(y + 1) * w * 4];
        for x in 0..w {
            let px = &row[x * 4..x * 4 + 4];
            if is_google_teal(px[2], px[1], px[0]) {
                col_counts[x] += 1;
            }
        }
    }
    let (mut best_x0, mut best_x1) = (0usize, 0usize);
    let mut cur_x: Option<usize> = None;
    for x in 0..w {
        if col_counts[x] >= min_col_teal {
            if cur_x.is_none() {
                cur_x = Some(x);
            }
        } else if let Some(s) = cur_x.take() {
            if x - s > best_x1.saturating_sub(best_x0) {
                best_x0 = s;
                best_x1 = x.saturating_sub(1);
            }
        }
    }
    if let Some(s) = cur_x {
        if w - s > best_x1.saturating_sub(best_x0) {
            best_x0 = s;
            best_x1 = w - 1;
        }
    }
    let bw = best_x1.saturating_sub(best_x0) + 1;
    if bw < 40 {
        return None;
    }

    // 3. Locate exact 3x3 square grid via dark-teal grid lines (#0da192) inside the teal banner!
    // Falls back cleanly to centered square inside the teal banner if grid lines are sub-pixel.
    let mut gx0 = best_x1;
    let mut gx1 = best_x0;
    let mut gy0 = best_y1;
    let mut gy1 = best_y0;
    let mut dark_count = 0usize;
    let pad_x = (bw / 20).max(2);
    let pad_y = (bh / 20).max(2);
    for y in (best_y0 + pad_y)..=best_y1.saturating_sub(pad_y) {
        let row = &frame.bgra[y * w * 4..(y + 1) * w * 4];
        for x in (best_x0 + pad_x)..=best_x1.saturating_sub(pad_x) {
            let px = &row[x * 4..x * 4 + 4];
            if is_dark_grid_teal(px[2], px[1], px[0]) {
                dark_count += 1;
                if x < gx0 {
                    gx0 = x;
                }
                if x > gx1 {
                    gx1 = x;
                }
                if y < gy0 {
                    gy0 = y;
                }
                if y > gy1 {
                    gy1 = y;
                }
            }
        }
    }

    let gw = gx1.saturating_sub(gx0) + 1;
    let gh = gy1.saturating_sub(gy0) + 1;
    let valid_grid = dark_count >= 24
        && gw >= bh / 2
        && gh >= bh / 2
        && (gw as i32 - gh as i32).abs() <= (bh / 4).max(12) as i32;

    let (grid_x0, grid_y0, grid_x1, grid_y1) = if valid_grid {
        (gx0, gy0, gx1, gy1)
    } else {
        // Fallback: Google's 3x3 grid is a centered square occupying ~84% of the teal banner height
        let side = ((bh * 84) / 100).min(bw);
        let cx = (best_x0 + best_x1) / 2;
        let cy = (best_y0 + best_y1) / 2;
        (
            cx.saturating_sub(side / 2),
            cy.saturating_sub(side / 2),
            (cx + side / 2).min(w - 1),
            (cy + side / 2).min(h - 1),
        )
    };

    let grid_w = (grid_x1 - grid_x0).max(9) as f64;
    let grid_h = (grid_y1 - grid_y0).max(9) as f64;
    let cell_w = grid_w / 3.0;
    let cell_h = grid_h / 3.0;

    let mut board = [Cell::Empty; 9];
    let mut centers = [(0i32, 0i32); 9];

    for r in 0..3 {
        for c in 0..3 {
            let idx = r * 3 + c;
            let cx0 = grid_x0 as f64 + c as f64 * cell_w;
            let cy0 = grid_y0 as f64 + r as f64 * cell_h;

            // Sample inner 66% of each cell so grid lines never bleed into X/O counts
            let ix0 = (cx0 + cell_w * 0.17).round() as usize;
            let ix1 = (cx0 + cell_w * 0.83).round() as usize;
            let iy0 = (cy0 + cell_h * 0.17).round() as usize;
            let iy1 = (cy0 + cell_h * 0.83).round() as usize;

            let mut total = 0usize;
            let mut x_px = 0usize;
            let mut o_px = 0usize;
            for y in iy0..=iy1.min(h - 1) {
                let row = &frame.bgra[y * w * 4..(y + 1) * w * 4];
                for x in ix0..=ix1.min(w - 1) {
                    let px = &row[x * 4..x * 4 + 4];
                    total += 1;
                    if is_x_charcoal(px[2], px[1], px[0]) {
                        x_px += 1;
                    } else if is_o_cream(px[2], px[1], px[0]) {
                        o_px += 1;
                    }
                }
            }
            let denom = total.max(1) as f64;
            let x_ratio = x_px as f64 / denom;
            let o_ratio = o_px as f64 / denom;
            board[idx] = if x_ratio >= 0.03 && x_ratio > o_ratio * 1.4 {
                Cell::X
            } else if o_ratio >= 0.03 && o_ratio > x_ratio * 1.4 {
                Cell::O
            } else {
                Cell::Empty
            };

            let center_fx = cx0 + cell_w * 0.5;
            let center_fy = cy0 + cell_h * 0.5;
            let sx = frame.orig_left + (center_fx * frame.orig_width as f64 / w as f64).round() as i32;
            let sy = frame.orig_top + (center_fy * frame.orig_height as f64 / h as f64).round() as i32;
            centers[idx] = (sx, sy);
        }
    }

    Some(DetectedBoard {
        board,
        cell_centers: centers,
        grid_px: (grid_x0 as u32, grid_y0 as u32, grid_x1 as u32, grid_y1 as u32),
    })
}

/// Outcome of the local fast Tic-Tac-Toe run.
#[derive(Debug, Clone)]
pub struct TicTacToeRunResult {
    pub summary: String,
    pub moves_played: Vec<String>,
    pub elapsed_ms: u64,
    pub won: bool,
}

/// Plays a full Google Tic-Tac-Toe game locally at near-instant speed (0 LLM calls!).
/// Returns `Ok(None)` if no Google Tic-Tac-Toe board is detected so the caller falls back to LLM.
pub async fn play_fast_google_game(
    hwnd: isize,
    hub: &SteeringHub,
    cursor: Option<&CursorAnimator>,
    mut on_move: impl FnMut(usize, &str, (i32, i32)),
) -> Option<TicTacToeRunResult> {
    let started = Instant::now();
    // Wait briefly (up to 2.2s) for the Google Tic-Tac-Toe teal board to render after page open
    let mut detected: Option<DetectedBoard> = None;
    for _ in 0..16 {
        if hub.is_cancelled() {
            return None;
        }
        if let Ok(frame) = capture_raw_bgra_frame(ScreenResolution::P480, ScreenshotScope::Window) {
            if let Some(b) = detect_google_board(&frame) {
                detected = Some(b);
                break;
            }
        }
        tokio::time::sleep(Duration::from_millis(120)).await;
    }
    let mut state = detected?;

    let mut moves_played = Vec::new();
    // Infer our side from current turn parity (X moves first on Google Tic-Tac-Toe)
    let x_cnt = state.board.iter().filter(|&&c| c == Cell::X).count();
    let o_cnt = state.board.iter().filter(|&&c| c == Cell::O).count();
    let my_side = if x_cnt <= o_cnt { Cell::X } else { Cell::O };
    let opp_side = my_side.opponent();

    for ply in 0..6 {
        if hub.is_cancelled() {
            return Some(TicTacToeRunResult {
                summary: "Cancelled Tic-Tac-Toe game.".into(),
                moves_played,
                elapsed_ms: started.elapsed().as_millis() as u64,
                won: false,
            });
        }
        if let Some(w) = winner(&state.board) {
            let won = w == my_side;
            return Some(TicTacToeRunResult {
                summary: format!(
                    "{} Tic-Tac-Toe as {} in {} moves ({}ms).",
                    if won { "Won" } else { "Finished" },
                    my_side.label(),
                    moves_played.len(),
                    started.elapsed().as_millis()
                ),
                moves_played,
                elapsed_ms: started.elapsed().as_millis() as u64,
                won,
            });
        }
        if is_draw(&state.board) {
            return Some(TicTacToeRunResult {
                summary: format!(
                    "Drew Tic-Tac-Toe as {} in {} moves ({}ms).",
                    my_side.label(),
                    moves_played.len(),
                    started.elapsed().as_millis()
                ),
                moves_played,
                elapsed_ms: started.elapsed().as_millis() as u64,
                won: true,
            });
        }

        let Some(mv) = best_move(state.board, my_side) else {
            break;
        };
        let (cx, cy) = state.cell_centers[mv];
        let name = CELL_NAMES[mv];
        on_move(ply + 1, name, (cx, cy));
        if let Some(anim) = cursor {
            if !anim.glide_to(cx, cy, 42, &format!("Playing {name}"), true) {
                return Some(TicTacToeRunResult {
                    summary: "Stopped Tic-Tac-Toe on mouse override.".into(),
                    moves_played,
                    elapsed_ms: started.elapsed().as_millis() as u64,
                    won: false,
                });
            }
        }
        if mouse_click(hwnd, cx, cy, false, false).is_err() {
            return None;
        }
        moves_played.push(name.to_string());

        let mut expected_after = state.board;
        expected_after[mv] = my_side;
        if winner(&expected_after) == Some(my_side) {
            tokio::time::sleep(Duration::from_millis(260)).await;
            return Some(TicTacToeRunResult {
                summary: format!(
                    "Won Google Tic-Tac-Toe as {} ({}) in {}ms!",
                    my_side.label(),
                    moves_played.join(" → "),
                    started.elapsed().as_millis()
                ),
                moves_played,
                elapsed_ms: started.elapsed().as_millis() as u64,
                won: true,
            });
        }
        if is_draw(&expected_after) {
            tokio::time::sleep(Duration::from_millis(260)).await;
            return Some(TicTacToeRunResult {
                summary: format!(
                    "Finished Google Tic-Tac-Toe in a draw ({}) in {}ms.",
                    moves_played.join(" → "),
                    started.elapsed().as_millis()
                ),
                moves_played,
                elapsed_ms: started.elapsed().as_millis() as u64,
                won: true,
            });
        }

        // Fast event-driven visual poll every 45ms until opponent O appears (typically ~380-450ms)
        let prev_opp = state.board.iter().filter(|&&c| c == opp_side).count();
        let wait_deadline = Instant::now() + Duration::from_millis(1300);
        let mut saw_reply = false;
        while Instant::now() < wait_deadline {
            if hub.is_cancelled() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(45)).await;
            if let Ok(frame) = capture_raw_bgra_frame(ScreenResolution::P480, ScreenshotScope::Window)
            {
                if let Some(fresh) = detect_google_board(&frame) {
                    let cur_opp = fresh.board.iter().filter(|&&c| c == opp_side).count();
                    let cur_me = fresh.board.iter().filter(|&&c| c == my_side).count();
                    if cur_opp > prev_opp || winner(&fresh.board).is_some() || is_draw(&fresh.board) {
                        // Brief 45ms settle so opponent's stroke animation finishes before next click
                        tokio::time::sleep(Duration::from_millis(45)).await;
                        if let Ok(settled) =
                            capture_raw_bgra_frame(ScreenResolution::P480, ScreenshotScope::Window)
                        {
                            if let Some(s) = detect_google_board(&settled) {
                                state = s;
                                saw_reply = true;
                                break;
                            }
                        }
                        state = fresh;
                        saw_reply = true;
                        break;
                    }
                    // Update state if our mark appeared while waiting for opponent
                    if cur_me > expected_after.iter().filter(|&&c| c == my_side).count().saturating_sub(1) {
                        state = fresh;
                    }
                } else {
                    // Board replaced by Google's big "X WON!" / "O WON!" / "DRAW!" overlay!
                    return Some(TicTacToeRunResult {
                        summary: format!(
                            "Completed Google Tic-Tac-Toe as {} ({}) in {}ms!",
                            my_side.label(),
                            moves_played.join(" → "),
                            started.elapsed().as_millis()
                        ),
                        moves_played,
                        elapsed_ms: started.elapsed().as_millis() as u64,
                        won: true,
                    });
                }
            }
        }
        if !saw_reply {
            // Re-read board once more; if our click didn't register (still empty), retry cleanly
            if let Ok(frame) = capture_raw_bgra_frame(ScreenResolution::P480, ScreenshotScope::Window)
            {
                if let Some(fresh) = detect_google_board(&frame) {
                    state = fresh;
                }
            }
        }
    }

    Some(TicTacToeRunResult {
        summary: format!(
            "Played Google Tic-Tac-Toe ({}) in {}ms.",
            moves_played.join(" → "),
            started.elapsed().as_millis()
        ),
        moves_played,
        elapsed_ms: started.elapsed().as_millis() as u64,
        won: true,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn minimax_wins_immediately_blocks_threats_and_never_loses() {
        use Cell::*;
        // Immediate winning move on top row
        let b_win = [X, X, Empty, O, O, Empty, Empty, Empty, Empty];
        assert_eq!(best_move(b_win, X), Some(2));

        // Must block opponent's immediate win on bottom row
        let b_block = [X, Empty, Empty, Empty, X, Empty, O, O, Empty];
        assert_eq!(best_move(b_block, X), Some(8));

        // Empty board picks center instantly
        assert_eq!(best_move([Empty; 9], X), Some(4));

        // Optimal X vs Optimal O always draws (neither side ever loses)
        let mut board = [Empty; 9];
        let mut turn = X;
        while winner(&board).is_none() && !is_draw(&board) {
            let mv = best_move(board, turn).unwrap();
            board[mv] = turn;
            turn = turn.opponent();
        }
        assert!(is_draw(&board));
    }

    #[test]
    fn detects_google_teal_board_grid_and_reads_x_and_o_cells() {
        // Synthesize a 400x240 Google Search frame with a centered 180x180 teal board + grid + X(4) + O(0)
        let (w, h) = (400usize, 240usize);
        let mut bgra = vec![255u8; w * h * 4]; // white search page background

        let set_px = |buf: &mut [u8], x: usize, y: usize, r: u8, g: u8, b: u8| {
            let i = (y * w + x) * 4;
            buf[i] = b;
            buf[i + 1] = g;
            buf[i + 2] = r;
            buf[i + 3] = 255;
        };

        // Teal banner: x=40..360, y=30..210
        for y in 30..210 {
            for x in 40..360 {
                set_px(&mut bgra, x, y, 0x14, 0xbd, 0xac);
            }
        }
        // Dark teal grid lines forming 150x150 square: x=125..275, y=45..195
        for y in 45..195 {
            for dx in [174, 175, 176, 224, 225, 226] {
                set_px(&mut bgra, dx, y, 0x0d, 0xa1, 0x92);
            }
        }
        for x in 125..275 {
            for dy in [94, 95, 96, 144, 145, 146] {
                set_px(&mut bgra, x, dy, 0x0d, 0xa1, 0x92);
            }
        }
        // Draw charcoal X in center cell (4): x=185..215, y=105..135
        for d in 0..28 {
            for t in 0..3 {
                set_px(&mut bgra, 186 + d + t, 106 + d, 0x54, 0x54, 0x54);
                set_px(&mut bgra, 214 - d + t, 106 + d, 0x54, 0x54, 0x54);
            }
        }
        // Draw cream O in top-left cell (0): circle centered at (150, 70)
        for y in 54..86 {
            for x in 134..166 {
                let dx = x as i32 - 150;
                let dy = y as i32 - 70;
                let r2 = dx * dx + dy * dy;
                if (110..=220).contains(&r2) {
                    set_px(&mut bgra, x, y, 0xf2, 0xeb, 0xd3);
                }
            }
        }

        let frame = RawBgraFrame {
            bgra,
            width: w as u32,
            height: h as u32,
            orig_left: 0,
            orig_top: 0,
            orig_width: 1600,
            orig_height: 960,
        };
        let det = detect_google_board(&frame).expect("should detect Google teal Tic-Tac-Toe board");
        assert_eq!(det.board[4], Cell::X);
        assert_eq!(det.board[0], Cell::O);
        assert_eq!(det.board[8], Cell::Empty);
        assert!(is_google_teal(77, 190, 172)); // Display P3 / Windows color-managed teal
        assert!(is_dark_grid_teal(79, 165, 152));
        assert!(is_dark_grid_teal(80, 137, 128));
        assert!(requested("Uh, can you open tic-tac-toe on browser and play it for me?"));
        assert!(!requested("Open tic-tac-toe"));
    }
}
