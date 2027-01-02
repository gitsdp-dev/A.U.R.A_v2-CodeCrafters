use anyhow::Result;
use std::{os::unix::process::CommandExt, path::Path};

pub fn run_sandbox_window_process(state_file: &Path) -> Result<()> {
    Err(buadive_core::linux::python(include_str!("sandbox.py"))
        .arg(state_file)
        .exec()
        .into())
}
