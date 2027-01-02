//! CLI version types kept for compatibility with `ProviderStatus`.
//! External subscription CLIs are removed in A.U.R.A. bridge mode.

use buadive_core::ProviderKind;
use serde::{Deserialize, Serialize};
use std::path::Path;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OutdatedCli {
    pub installed: String,
    pub required: String,
    pub update_command: String,
}

impl OutdatedCli {
    pub fn message(&self, name: &str) -> String {
        format!("{name} CLI {} is outdated (requires {}).", self.installed, self.required)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CliVersion {
    Supported,
    Outdated(OutdatedCli),
    Unknown,
}

pub async fn check_version(_kind: &ProviderKind, _path: &Path) -> CliVersion {
    CliVersion::Supported
}
