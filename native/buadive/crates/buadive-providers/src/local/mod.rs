//! Disabled stub for upstream `local/` offline llama-server packs.
//! A.U.R.A. uses its own local/cloud pipeline without downloading extra vision/reflex models.

pub mod local_reflex {
    use anyhow::{anyhow, Result};
    use std::path::PathBuf;

    #[derive(Debug, Clone, Default)]
    pub struct LocalReflexStatus {
        pub ready: bool,
    }

    impl LocalReflexStatus {
        pub fn is_ready(&self) -> bool {
            false
        }
    }

    #[derive(Debug, Clone)]
    pub struct LocalReflexReply {
        pub raw_text: String,
        pub raw_ril: String,
        pub decision: crate::ril::ReflexDecision,
        pub elapsed_ms: u64,
    }

    #[derive(Clone, Default)]
    pub struct LocalReflexClient;

    impl LocalReflexClient {
        pub fn new() -> Self {
            Self
        }

        pub async fn infer(
            &self,
            _goal: &str,
            _is_final: bool,
            _recent: &[String],
            _dom: &str,
        ) -> Result<LocalReflexReply> {
            Err(anyhow!("Local reflex model pack is disabled in A.U.R.A."))
        }

        pub async fn shutdown(&self) {}
    }

    pub fn discover_local_reflex() -> LocalReflexStatus {
        LocalReflexStatus::default()
    }

    pub fn reflex_pack_dir() -> PathBuf {
        PathBuf::new()
    }
}

pub mod onejev {
    use anyhow::{anyhow, Result};
    use std::path::PathBuf;

    #[derive(Debug, Clone, Default)]
    pub struct OneJevStatus {
        pub ready: bool,
        pub vision: bool,
    }

    impl OneJevStatus {
        pub fn is_ready(&self) -> bool {
            false
        }

        pub fn has_vision(&self) -> bool {
            false
        }
    }

    #[derive(Debug, Clone, Default)]
    pub struct LiveVisualEyeSummary {
        pub summary: String,
        pub elapsed_ms: u64,
    }

    #[derive(Debug, Clone, Default)]
    pub struct VisualCheckResult {
        pub ok: bool,
        pub reason: String,
    }

    #[derive(Clone, Default)]
    pub struct OneJevClient;

    impl OneJevClient {
        pub fn is_background_busy(&self) -> bool {
            false
        }

        pub fn is_foreground_busy(&self) -> bool {
            false
        }

        pub async fn locate_visual_point(
            &self,
            _target: &str,
            _image_b64: &str,
            _rect: (i32, i32, i32, i32),
        ) -> Result<Option<((i32, i32), u64)>> {
            Ok(None)
        }

        pub async fn infer_vision_ril(
            &self,
            _goal: &str,
            _is_final: bool,
            _image_b64: &str,
            _rect: (i32, i32, i32, i32),
        ) -> Result<crate::local_reflex::LocalReflexReply> {
            Err(anyhow!("Local OneJev vision pack is disabled in A.U.R.A."))
        }

        pub async fn infer_stream_ril(
            &self,
            _goal: &str,
            _prev_b64: &str,
            _curr_b64: &str,
            _rect: (i32, i32, i32, i32),
        ) -> Result<crate::local_reflex::LocalReflexReply> {
            Err(anyhow!("Local OneJev stream pack is disabled in A.U.R.A."))
        }

        pub async fn describe_screen_live(
            &self,
            _title: &str,
            _goal: &str,
            _image_b64: &str,
        ) -> Result<LiveVisualEyeSummary> {
            Err(anyhow!("Local OneJev vision pack is disabled in A.U.R.A."))
        }
    }

    static SHARED: OneJevClient = OneJevClient;

    pub fn shared_onejev() -> &'static OneJevClient {
        &SHARED
    }

    pub fn discover_onejev() -> OneJevStatus {
        OneJevStatus::default()
    }

    pub fn discover_dive_vision() -> OneJevStatus {
        OneJevStatus::default()
    }

    pub fn onejev_pack_dir() -> PathBuf {
        PathBuf::new()
    }

    pub fn vision_pack_dir() -> PathBuf {
        PathBuf::new()
    }
}
