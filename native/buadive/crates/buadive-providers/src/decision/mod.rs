//! External decision-model clients (TypeSafe Jev) are removed in A.U.R.A.
//! Minimal stub kept only for type compatibility with upstream module paths.

pub mod jev {
    #[derive(Debug, Clone, Default)]
    pub struct Navigation {
        pub action: String,
    }
}
