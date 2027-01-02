//! Time-bounded move selection for computer opponents. No opening book.
use cozy_chess::{Board, Color, Move, Piece, Square};
use std::time::{Duration, Instant};

const MATE: i32 = 30000;

fn value(piece: Piece) -> i32 {
    [100, 320, 335, 505, 930, 0][piece as usize]
}

fn distance(a: Square, b: Square) -> i32 {
    (a.file() as i32 - b.file() as i32)
        .abs()
        .max((a.rank() as i32 - b.rank() as i32).abs())
}

fn evaluate(board: &Board) -> i32 {
    let side = board.side_to_move();
    let mut score = 0;
    for c in [side, !side] {
        let mut subtotal = 0;
        for piece in Piece::ALL {
            let pieces = board.pieces(piece) & board.colors(c);
            subtotal += value(piece) * pieces.len() as i32;
            for sq in pieces {
                let f = sq.file() as i32;
                let r = if c == Color::White {
                    sq.rank() as i32
                } else {
                    7 - sq.rank() as i32
                };
                let center = 14 - (2 * f - 7).abs() - (2 * r - 7).abs();
                subtotal += match piece {
                    Piece::Pawn => r * r * 2 + center,
                    Piece::Knight | Piece::Bishop => center * 4,
                    Piece::King if board.occupied().len() <= 10 => center * 4,
                    Piece::King => -center * 2,
                    _ => center,
                };
            }
        }
        score += if c == side { subtotal } else { -subtotal };
    }
    if board.occupied().len() <= 10 && score.abs() > 350 {
        score += score.signum() * 12 * (7 - distance(board.king(side), board.king(!side)));
    }
    score
}

fn moves(board: &Board, best: Option<Move>) -> Vec<Move> {
    let mut all = Vec::with_capacity(40);
    board.generate_moves(|list| {
        all.extend(list);
        false
    });
    all.sort_by_cached_key(|m| {
        if Some(*m) == best {
            return -50000;
        }
        let gain = board.piece_on(m.to).map_or(0, value) + m.promotion.map_or(0, value);
        if gain > 0 {
            board.piece_on(m.from).map_or(0, value) - 10 * gain
        } else {
            0
        }
    });
    all
}

struct Search {
    deadline: Instant,
    nodes: usize,
}
impl Search {
    fn score(&mut self, b: &Board, depth: i32, ply: i32, mut alpha: i32, beta: i32) -> Option<i32> {
        self.nodes += 1;
        if self.nodes % 128 == 0 && Instant::now() >= self.deadline {
            return None;
        }
        let check = !b.checkers().is_empty();
        let all = moves(b, None);
        if all.is_empty() {
            return Some(if check { -MATE + ply } else { 0 });
        }
        if b.halfmove_clock() >= 100 {
            return Some(0);
        }
        if depth <= 0 && (!check || depth <= -3) {
            let stand = evaluate(b);
            if stand >= beta || depth <= -3 {
                return Some(stand);
            }
            alpha = alpha.max(stand);
        }
        for mv in all {
            if depth <= 0
                && !check
                && mv.promotion.is_none()
                && !b.colors(!b.side_to_move()).has(mv.to)
            {
                continue;
            }
            let mut next = b.clone();
            next.play_unchecked(mv);
            let s = -self.score(&next, depth - 1, ply + 1, -beta, -alpha)?;
            if s >= beta {
                return Some(s);
            }
            alpha = alpha.max(s);
        }
        Some(alpha)
    }
}

/// Finish every candidate at the same depth before replacing the previous result.
pub(crate) fn choose(board: &Board, history: &[u64], budget: Duration) -> Option<Move> {
    let mut search = Search {
        deadline: Instant::now() + budget,
        nodes: 0,
    };
    let mut best = None;
    for depth in 1..=8 {
        let mut top = -MATE - 1;
        let mut picked = None;
        for mv in moves(board, best) {
            let mut child = board.clone();
            child.play_unchecked(mv);
            if child.status() == cozy_chess::GameStatus::Won {
                return Some(mv);
            }
            let penalty = if history.contains(&child.hash()) {
                80
            } else {
                0
            };
            let Some(score) =
                search.score(&child, depth - 1, 1, -MATE, (-top - penalty).max(-MATE))
            else {
                return best.or(picked);
            };
            if -score - penalty > top {
                top = -score - penalty;
                picked = Some(mv);
            }
        }
        best = picked;
        if top > MATE - 100 || Instant::now() >= search.deadline {
            break;
        }
    }
    best
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn finishes_mate_in_one_and_leaves_stalemates_alone() {
        for fen in [
            "7k/5Q2/6K1/8/8/8/8/8 w - - 0 1",
            "8/8/8/8/8/6k1/5q2/7K b - - 0 1",
        ] {
            let mut b: Board = fen.parse().unwrap();
            let mv = choose(&b, &[], Duration::from_millis(50)).unwrap();
            b.play(mv);
            assert_eq!(b.status(), cozy_chess::GameStatus::Won);
        }
        let stale: Board = "7k/5Q2/6K1/8/8/8/8/8 b - - 0 1".parse().unwrap();
        assert_eq!(choose(&stale, &[], Duration::from_millis(5)), None);
    }
}
