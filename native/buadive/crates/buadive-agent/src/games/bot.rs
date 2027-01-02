//! Read the computer board from BUA Dive's accessibility snapshot.
use crate::harness::{
    chess_board_rect, is_chess_game_over, is_chess_move_number, is_chess_san_move,
};
use anyhow::{Result, ensure};
use buadive_uia::{Rect, UiSnapshot};
use cozy_chess::{
    Board, Color, GameStatus, Move,
    util::{display_san_move, display_uci_move, parse_san_move},
};
use std::time::{Duration, Instant};

pub(crate) fn requested(goal: &str) -> bool {
    let g = goal.to_ascii_lowercase();
    let words = g.split(|c: char| !c.is_alphanumeric()).collect::<Vec<_>>();
    let has = |w: &str| words.contains(&w);
    (has("checkmate")
        || ((has("beat") || has("win") || has("play")) && (has("bot") || has("computer"))))
        && ![
            "not", "don", "dont", "stop", "avoid", "explain", "show", "how", "if", "suggest",
            "hint", "analyze", "analyse", "resign", "rematch", "instead", "only", "before",
            "after", "without", "then",
        ]
        .iter()
        .any(|w| has(w))
}

fn computer(s: &UiSnapshot) -> bool {
    let mut docs = s.nodes.iter().filter(|n| n.role == "doc");
    let Some(url) = docs.next().and_then(|n| n.value.as_deref()) else {
        return false;
    };
    docs.next().is_none()
        && matches!(
            url.split(['?', '#']).next().unwrap().trim_end_matches('/'),
            "https://www.chess.com/play/computer" | "https://chess.com/play/computer"
        )
}

fn side(s: &UiSnapshot) -> Option<Color> {
    // Dia exposes player orientation via the Explorer link even with the board drawn on canvas.
    let url = s
        .nodes
        .iter()
        .find(|n| n.role == "link" && n.name == "Explorer")?
        .value
        .as_deref()?;
    let query = url.strip_prefix("https://www.chess.com/analysis/explorer?")?;
    match query.split('&').find_map(|p| p.strip_prefix("color="))? {
        "white" => Some(Color::White),
        "black" => Some(Color::Black),
        _ => None,
    }
}

fn active(s: &UiSnapshot) -> bool {
    computer(s)
        && s.nodes
            .iter()
            .any(|n| n.role == "btn" && n.name == "Resign" && n.is_enabled)
        && !s
            .nodes
            .iter()
            .any(|n| n.role == "btn" && n.name == "Cancel")
        && !is_chess_game_over(s)
}

/// Preserve a previously verified prefix only when visible rows still overlap it.
fn replay<'a>(
    names: impl Iterator<Item = &'a str>,
    previous: &[String],
) -> Option<(Board, Vec<String>, Vec<u64>)> {
    let mut entries = Vec::new();
    let mut expecting = None;
    let mut initial = false;
    for name in names.map(str::trim) {
        if name == "Starting Position" {
            initial = true;
        }
        if is_chess_move_number(name) {
            let ply = (name
                .trim_end_matches('.')
                .parse::<usize>()
                .ok()?
                .checked_sub(1)?)
                * 2;
            if entries.is_empty() {
                if ply > 0 && ply >= previous.len() {
                    return None;
                }
                entries.extend_from_slice(&previous[..ply]);
            }
            if entries.len() != ply || expecting.is_some() {
                return None;
            }
            expecting = Some(2);
        } else if let Some(left) = expecting {
            if !is_chess_san_move(name) {
                return None;
            }
            entries.push(name.trim_end_matches(['!', '?']).to_owned());
            expecting = if left == 1 { None } else { Some(1) };
        }
    }
    if expecting == Some(2) || (entries.is_empty() && !initial) || !entries.starts_with(previous) {
        return None;
    }
    let mut board = Board::default();
    let mut hashes = vec![board.hash()];
    for san in &entries {
        let mv = parse_san_move(&board, &san.replace('0', "O")).ok()?;
        if !board.is_legal(mv) {
            return None;
        }
        board.play_unchecked(mv);
        hashes.push(board.hash());
    }
    Some((board, entries, hashes))
}

pub(crate) struct Game {
    hwnd: isize,
    color: Color,
    pub moves: Vec<String>,
    board: Board,
    history: Vec<u64>,
    rect: Rect,
}

fn position(s: &UiSnapshot, previous: &[String]) -> Option<(Board, Vec<String>, Vec<u64>)> {
    replay(
        s.nodes
            .iter()
            .filter(|n| n.role == "text")
            .map(|n| n.name.as_str()),
        previous,
    )
}

impl Game {
    pub async fn start(s: &UiSnapshot, uia: &buadive_uia::UiaEngine) -> Option<Self> {
        if !active(s) {
            return None;
        }
        let color = side(s)?;
        let (board, moves, history) = if let Some(pos) = position(s, &[]) {
            pos
        } else {
            let doc = s.nodes.iter().find(|n| n.role == "doc")?;
            let rows = uia.read_text_rows(doc.id.clone()).await.ok()?;
            let full = replay(rows.iter().map(String::as_str), &[])?;
            // Confirm that today's visible tail agrees with the history we just read.
            position(s, &full.1)?
        };
        let rect = chess_board_rect(s)?;
        Some(Self {
            hwnd: s.window.hwnd,
            color,
            moves,
            board,
            history,
            rect,
        })
    }

    pub fn next(&self) -> Option<Move> {
        if self.board.side_to_move() != self.color {
            return None;
        }
        crate::search::choose(&self.board, &self.history, Duration::from_millis(65))
    }
    pub fn label(&self, mv: Move) -> String {
        display_san_move(&self.board, mv).to_string()
    }

    pub async fn play(
        &mut self,
        mv: Option<Move>,
        uia: &buadive_uia::UiaEngine,
        cursor: Option<&buadive_cursor::CursorAnimator>,
    ) -> Result<(UiSnapshot, Option<bool>)> {
        let mut expected = self.board.clone();
        let mut required = self.moves.len();
        if let Some(mv) = mv {
            let uci = display_uci_move(&self.board, mv).to_string();
            let bytes = uci.as_bytes();
            for pair in bytes[..4].chunks_exact(2) {
                let mut file = (pair[0] - b'a') as i32;
                let mut rank = (b'8' - pair[1]) as i32;
                if self.color == Color::Black {
                    file = 7 - file;
                    rank = 7 - rank;
                }
                let x = self.rect.left + (2 * file + 1) * self.rect.width() / 16;
                let y = self.rect.top + (2 * rank + 1) * self.rect.height() / 16;
                if let Some(c) = cursor {
                    ensure!(
                        c.glide_to(x, y, 55, self.label(mv), true),
                        "Cancelled by user."
                    );
                }
                buadive_cursor::input::window_tap(self.hwnd, x, y)?;
                tokio::time::sleep(Duration::from_millis(12)).await;
            }
            expected.play_unchecked(mv);
            required += 1;
        }
        let started = Instant::now();
        loop {
            let s = uia.snapshot_foreground(240).await?;
            ensure!(
                s.window.hwnd == self.hwnd && computer(&s),
                "Computer board left the foreground."
            );
            if let Some((b, moves, history)) = position(&s, &self.moves) {
                if moves.len() >= required {
                    ensure!(
                        history[required] == expected.hash(),
                        "The recorded move differed from the selected move."
                    );
                    let status = b.status();
                    if status != GameStatus::Ongoing || is_chess_game_over(&s) {
                        self.moves = moves;
                        return Ok((
                            s,
                            Some(status == GameStatus::Won && b.side_to_move() != self.color),
                        ));
                    }
                    if b.side_to_move() == self.color
                        && moves.len() == required + 1
                        && active(&s)
                        && side(&s) == Some(self.color)
                    {
                        ensure!(
                            chess_board_rect(&s) == Some(self.rect),
                            "Board layout changed."
                        );
                        self.board = b;
                        self.moves = moves;
                        self.history = history;
                        return Ok((s, None));
                    }
                }
            }
            ensure!(
                started.elapsed() < Duration::from_secs(8),
                "Could not verify the computer's reply. Stopped before repeating a move."
            );
            tokio::time::sleep(Duration::from_millis(55)).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn dia_rehearsal_replays_and_continues_after_scrolling() {
        let (b,moves,hashes)=replay("1. e4 e6 2. d4 g6 3. Bc4 b6 4. Nf3 Bc5 5. dxc5 a5 6. Qd4 Nf6 7. Bg5 Rg8 8. Bxf6 b5 9. Bxd8 Kxd8 10. Qf6+ Ke8 11. Qxf7+ Kxf7 12. Bxb5 Ke8".split_whitespace(),&[]).unwrap();
        assert_eq!(moves.len(), 24);
        let mv = crate::search::choose(&b, &hashes, Duration::from_millis(65)).unwrap();
        assert!(b.is_legal(mv));
        assert!(replay("12. Bxb5 Ke8".split_whitespace(), &moves).is_some());
        assert!(replay("12. Bxb5 Ke8".split_whitespace(), &[]).is_none());
        assert!(replay("1. e4 e6 3. d4".split_whitespace(), &[]).is_none());
        assert!(replay("1. e5".split_whitespace(), &[]).is_none());
        assert!(replay("1. d4".split_whitespace(), &moves).is_none());
    }
    #[cfg(not(windows))]
    fn match_app_dpi() {}
    #[cfg(windows)]
    fn match_app_dpi() {
        use windows::Win32::UI::HiDpi::*;
        unsafe {
            let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        }
    }

    #[tokio::test]
    #[ignore = "Requires a foreground Chess.com computer game. Captures only the board."]
    async fn inspect_computer_board() -> Result<()> {
        match_app_dpi();
        let uia = buadive_uia::UiaEngine::start()?;
        let s = uia.snapshot_foreground(240).await?;
        let game = Game::start(&s, &uia)
            .await
            .ok_or_else(|| anyhow::anyhow!("No active computer game"))?;
        let r = game.rect;
        let shot = buadive_cursor::capture_screenshot(
            buadive_cursor::ScreenResolution::P480,
            buadive_cursor::ScreenshotScope::Region {
                left: r.left,
                top: r.top,
                width: r.width(),
                height: r.height(),
            },
            &[],
        )?;
        let path =
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../target/bot-board.b64");
        std::fs::write(path, shot.base64_data)?;
        println!("{} | {:?} | {:?}", game.board, r, game.color);
        Ok(())
    }

    #[tokio::test]
    #[ignore = "Plays one actual move on the foreground Chess.com computer board"]
    async fn live_bot_reply() -> Result<()> {
        match_app_dpi();
        let uia = buadive_uia::UiaEngine::start()?;
        let s = uia.snapshot_foreground(240).await?;
        let mut game = Game::start(&s, &uia)
            .await
            .ok_or_else(|| anyhow::anyhow!("No active computer game"))?;
        let mv = game.next();
        let start = Instant::now();
        println!("{} | {:?} | {:?}", game.board, game.rect, mv);
        let before = buadive_cursor::cursor_pos();
        let result = game.play(mv, &uia, None).await;
        let after = buadive_cursor::cursor_pos();
        println!(
            "Mouse unchanged: {} {:?} {:?}",
            before == after,
            before,
            after
        );
        let (_, end) = result?;
        assert_eq!(before, after, "Mouse position changed during the test");
        println!(
            "Observed {:?} in {:?}; outcome {:?}",
            game.moves,
            start.elapsed(),
            end
        );
        Ok(())
    }

    #[test]
    fn require_game_instruction() {
        assert!(requested("Checkmate him as fast as you can!"));
        for s in [
            "How can I checkmate?",
            "don't checkmate",
            "open chess",
            "resign and rematch then checkmate",
            "estimate the winner",
        ] {
            assert!(!requested(s));
        }
    }
}
