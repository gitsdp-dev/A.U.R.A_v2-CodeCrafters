use super::*;
pub(super) fn write_files(paths: &[PathBuf]) -> Result<()> {
    clipboard()?.set().file_list(paths)?;
    Ok(())
}
