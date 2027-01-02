//! What this computer has, for suggesting local models.

use std::sync::OnceLock;

/// RAM the system can use, in whole GiB. `None` when it will not say.
pub fn installed_memory_gib() -> Option<u64> {
    static GIB: OnceLock<Option<u64>> = OnceLock::new();
    *GIB.get_or_init(|| installed_bytes().map(|bytes| bytes >> 30))
}

#[cfg(windows)]
fn installed_bytes() -> Option<u64> {
    #[repr(C)]
    #[derive(Default)]
    struct MemoryStatusEx {
        length: u32,
        load: u32,
        total_physical: u64,
        rest: [u64; 6],
    }
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GlobalMemoryStatusEx(status: *mut MemoryStatusEx) -> i32;
    }
    let mut status = MemoryStatusEx { length: size_of::<MemoryStatusEx>() as u32, ..Default::default() };
    // SAFETY: `status` is laid out as MEMORYSTATUSEX and carries its own size.
    (unsafe { GlobalMemoryStatusEx(&mut status) } != 0).then_some(status.total_physical)
}

#[cfg(target_os = "macos")]
fn installed_bytes() -> Option<u64> {
    unsafe extern "C" {
        fn sysctlbyname(
            name: *const std::ffi::c_char,
            old: *mut std::ffi::c_void,
            old_len: *mut usize,
            new: *mut std::ffi::c_void,
            new_len: usize,
        ) -> std::ffi::c_int;
    }
    let mut bytes = 0u64;
    let mut len = size_of::<u64>();
    // SAFETY: `hw.memsize` writes one u64 into a buffer of that length.
    let status = unsafe {
        sysctlbyname(c"hw.memsize".as_ptr(), (&raw mut bytes).cast(), &mut len, std::ptr::null_mut(), 0)
    };
    (status == 0).then_some(bytes)
}

#[cfg(not(any(windows, target_os = "macos")))]
fn installed_bytes() -> Option<u64> {
    let info = std::fs::read_to_string("/proc/meminfo").ok()?;
    let line = info.lines().find_map(|line| line.strip_prefix("MemTotal:"))?;
    let kib: u64 = line.split_whitespace().next()?.parse().ok()?;
    Some(kib * 1024)
}

#[test]
fn reads_this_computers_memory() {
    assert!(installed_memory_gib().is_some_and(|gib| gib >= 1));
}
