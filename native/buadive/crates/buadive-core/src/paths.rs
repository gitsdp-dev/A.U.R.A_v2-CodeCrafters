//! Per-user folders. Windows uses its environment variables, macOS uses `~/Library`.
use std::path::PathBuf;

/// Named in the instructions sent to models.
pub const OS: &str = if cfg!(windows) {
    "Windows"
} else if cfg!(target_os = "linux") {
    "Linux"
} else {
    "macOS"
};
pub const TRANSCRIBE_LIB: &str = if cfg!(windows) {
    "transcribe.dll"
} else if cfg!(target_os = "linux") {
    "libtranscribe.so"
} else {
    "libtranscribe.dylib"
};
pub const ONNX_LIB: &str = if cfg!(windows) {
    "onnxruntime.dll"
} else if cfg!(target_os = "linux") {
    "libonnxruntime.so"
} else {
    "libonnxruntime.dylib"
};

pub fn home_dir() -> Option<PathBuf> {
    std::env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" })
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
}

#[cfg(target_os = "macos")]
fn app_support() -> Option<PathBuf> {
    home_dir().map(|h| h.join("Library").join("Application Support"))
}

#[cfg(target_os = "linux")]
fn xdg(var: &str, fallback: &str) -> Option<PathBuf> {
    std::env::var_os(var)
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .or_else(|| home_dir().map(|p| p.join(fallback)))
}

/// Parent of the settings folder. Settings can hold API keys, so temp is only a last resort.
pub fn config_root() -> PathBuf {
    if let Some(dir) = std::env::var_os("AURA_ENGINE_DATA_DIR").filter(|v| !v.is_empty()) {
        return PathBuf::from(dir);
    }
    #[cfg(windows)]
    let root = std::env::var_os("APPDATA").map(PathBuf::from);
    #[cfg(target_os = "macos")]
    let root = app_support();
    #[cfg(target_os = "linux")]
    let root = xdg("XDG_CONFIG_HOME", ".config");
    root.unwrap_or_else(std::env::temp_dir)
}

/// Parent of large local files such as speech models.
pub fn local_data_root() -> Option<PathBuf> {
    if let Some(dir) = std::env::var_os("AURA_ENGINE_DATA_DIR").filter(|v| !v.is_empty()) {
        return Some(PathBuf::from(dir));
    }
    #[cfg(windows)]
    return std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    #[cfg(target_os = "macos")]
    return app_support();
    #[cfg(target_os = "linux")]
    return xdg("XDG_DATA_HOME", ".local/share");
}

#[cfg(all(test, target_os = "macos"))]
#[test]
fn settings_live_in_application_support_not_temp() {
    let home = home_dir().expect("HOME");
    let path = crate::AppConfig::config_path();
    assert!(path.starts_with(home.join("Library/Application Support/BUADive-Computer")));
    assert!(!path.starts_with(std::env::temp_dir()));
    assert_eq!(
        local_data_root(),
        Some(home.join("Library/Application Support"))
    );
}
