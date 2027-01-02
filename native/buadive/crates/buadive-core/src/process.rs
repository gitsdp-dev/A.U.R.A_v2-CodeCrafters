//! Keeps helper processes from outliving the process that started them.
//!
//! On Windows a child survives its parent, and `kill_on_drop` never runs for a
//! client held in a `static` or when the parent is terminated. A Job Object with
//! `KILL_ON_JOB_CLOSE` covers both, because the OS closes the handle at exit.

use std::io;

#[cfg(windows)]
mod ffi {
    use core::ffi::c_void;

    pub const EXTENDED_LIMIT_INFORMATION: u32 = 9;
    pub const KILL_ON_JOB_CLOSE: u32 = 0x0000_2000;

    #[repr(C)]
    #[derive(Default)]
    pub struct BasicLimits {
        pub per_process_user_time_limit: i64,
        pub per_job_user_time_limit: i64,
        pub limit_flags: u32,
        pub minimum_working_set_size: usize,
        pub maximum_working_set_size: usize,
        pub active_process_limit: u32,
        pub affinity: usize,
        pub priority_class: u32,
        pub scheduling_class: u32,
    }

    #[repr(C)]
    #[derive(Default)]
    pub struct ExtendedLimits {
        pub basic: BasicLimits,
        pub io_counters: [u64; 6],
        pub process_memory_limit: usize,
        pub job_memory_limit: usize,
        pub peak_process_memory_used: usize,
        pub peak_job_memory_used: usize,
    }

    #[link(name = "kernel32")]
    unsafe extern "system" {
        pub fn CreateJobObjectW(attributes: *const c_void, name: *const u16) -> *mut c_void;
        pub fn SetInformationJobObject(job: *mut c_void, class: u32, info: *const c_void, len: u32) -> i32;
        pub fn AssignProcessToJobObject(job: *mut c_void, process: *mut c_void) -> i32;
        pub fn CloseHandle(handle: *mut c_void) -> i32;
    }
}

/// A Job Object whose members are killed when it is dropped or this process
/// exits. Does nothing outside Windows.
pub struct KillOnCloseJob {
    #[cfg(windows)]
    handle: usize,
}

impl KillOnCloseJob {
    #[cfg(windows)]
    pub fn new() -> io::Result<Self> {
        let handle = unsafe { ffi::CreateJobObjectW(core::ptr::null(), core::ptr::null()) };
        if handle.is_null() {
            return Err(io::Error::last_os_error());
        }
        let job = Self { handle: handle as usize };
        let mut limits = ffi::ExtendedLimits::default();
        limits.basic.limit_flags = ffi::KILL_ON_JOB_CLOSE;
        let ok = unsafe {
            ffi::SetInformationJobObject(
                handle,
                ffi::EXTENDED_LIMIT_INFORMATION,
                (&raw const limits).cast(),
                size_of::<ffi::ExtendedLimits>() as u32,
            )
        };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(job)
    }

    #[cfg(not(windows))]
    pub fn new() -> io::Result<Self> {
        Ok(Self {})
    }

    #[cfg(windows)]
    pub fn assign_handle(&self, process: std::os::windows::io::RawHandle) -> io::Result<()> {
        let ok = unsafe { ffi::AssignProcessToJobObject(self.handle as *mut _, process.cast()) };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    pub fn assign_child(&self, child: &std::process::Child) -> io::Result<()> {
        #[cfg(windows)]
        {
            use std::os::windows::io::AsRawHandle;
            self.assign_handle(child.as_raw_handle())
        }
        #[cfg(not(windows))]
        {
            let _ = child;
            Ok(())
        }
    }
}

#[cfg(windows)]
impl Drop for KillOnCloseJob {
    fn drop(&mut self) {
        unsafe {
            ffi::CloseHandle(self.handle as *mut _);
        }
    }
}

/// Kill `child` when this process exits, however it exits. Returns false when
/// that could not be arranged, which is always the case outside Windows.
pub fn kill_with_this_process(child: &tokio::process::Child) -> bool {
    #[cfg(windows)]
    {
        static JOB: std::sync::OnceLock<Option<KillOnCloseJob>> = std::sync::OnceLock::new();
        let job = JOB.get_or_init(|| KillOnCloseJob::new().ok());
        match (job, child.raw_handle()) {
            (Some(job), Some(handle)) => job.assign_handle(handle).is_ok(),
            _ => false,
        }
    }
    #[cfg(not(windows))]
    {
        let _ = child;
        false
    }
}

#[cfg(all(test, windows))]
mod tests {
    use super::*;
    use std::time::{Duration, Instant};

    #[test]
    fn closing_the_job_kills_its_member() {
        let job = KillOnCloseJob::new().expect("job object");
        let mut child = std::process::Command::new("ping")
            .args(["-n", "30", "127.0.0.1"])
            .stdout(std::process::Stdio::null())
            .spawn()
            .expect("spawn ping");
        job.assign_child(&child).expect("assign");
        assert!(child.try_wait().expect("poll").is_none(), "child should still be running");
        drop(job);
        let deadline = Instant::now() + Duration::from_secs(5);
        while child.try_wait().expect("poll").is_none() {
            assert!(Instant::now() < deadline, "child outlived its job");
            std::thread::sleep(Duration::from_millis(20));
        }
    }
}
