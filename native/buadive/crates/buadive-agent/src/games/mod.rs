//! Built-in local game engines and their Linux board / visual helpers: chess, tic-tac-toe,
//! falling blocks, repeated game contacts and browser gameplay input.

pub(crate) mod bot;
#[cfg(target_os = "linux")]
pub(crate) mod linux_blocks;
#[cfg(target_os = "linux")]
pub(crate) mod linux_board;
#[cfg(target_os = "linux")]
pub(crate) mod linux_gameplay;
#[cfg(target_os = "linux")]
pub(crate) mod repeat_game;
pub(crate) mod search;
pub mod tictactoe;
