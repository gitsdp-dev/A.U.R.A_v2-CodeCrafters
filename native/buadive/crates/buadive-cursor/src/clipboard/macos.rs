use anyhow::{Context, Result};
use std::path::PathBuf;

pub(super) fn write_files(paths: &[PathBuf]) -> Result<()> {
    arboard::Clipboard::new()
        .context("failed to open the clipboard")?
        .set()
        .file_list(paths)
        .context("failed to copy files to the clipboard")
}
