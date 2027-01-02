//! `CF_HDROP` file copies, identical to Ctrl+C in File Explorer.
use anyhow::{anyhow, Result};
use std::ffi::c_void;
use std::path::PathBuf;

const CF_HDROP: u32 = 15;
const GMEM_MOVEABLE: u32 = 0x0002;
const GMEM_ZEROINIT: u32 = 0x0040;

#[repr(C)]
struct DropFilesHeader {
    p_files: u32,
    pt_x: i32,
    pt_y: i32,
    f_nc: i32,
    f_wide: i32,
}

#[link(name = "user32")]
unsafe extern "system" {
    fn OpenClipboard(hwnd_new_owner: *mut c_void) -> i32;
    fn EmptyClipboard() -> i32;
    fn SetClipboardData(u_format: u32, h_mem: *mut c_void) -> *mut c_void;
    fn CloseClipboard() -> i32;
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GlobalAlloc(u_flags: u32, dw_bytes: usize) -> *mut c_void;
    fn GlobalLock(h_mem: *mut c_void) -> *mut c_void;
    fn GlobalUnlock(h_mem: *mut c_void) -> i32;
    fn GlobalFree(h_mem: *mut c_void) -> *mut c_void;
}

pub(super) fn write_files(resolved: &[PathBuf]) -> Result<()> {
    let payload = build_cf_hdrop_bytes(resolved);
    unsafe {
        let hglobal = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, payload.len());
        if hglobal.is_null() {
            return Err(anyhow!("GlobalAlloc failed for CF_HDROP"));
        }
        let ptr = GlobalLock(hglobal) as *mut u8;
        if ptr.is_null() {
            GlobalFree(hglobal);
            return Err(anyhow!("GlobalLock failed for CF_HDROP"));
        }
        std::ptr::copy_nonoverlapping(payload.as_ptr(), ptr, payload.len());
        GlobalUnlock(hglobal);

        if OpenClipboard(std::ptr::null_mut()) == 0 {
            GlobalFree(hglobal);
            return Err(anyhow!("OpenClipboard failed"));
        }
        EmptyClipboard();
        let set_ok = !SetClipboardData(CF_HDROP, hglobal).is_null();
        CloseClipboard();
        if !set_ok {
            GlobalFree(hglobal);
            return Err(anyhow!("SetClipboardData(CF_HDROP) failed"));
        }
    }
    Ok(())
}

fn build_cf_hdrop_bytes(paths: &[PathBuf]) -> Vec<u8> {
    let header_size = std::mem::size_of::<DropFilesHeader>();
    let mut utf16: Vec<u16> = Vec::new();
    for p in paths {
        utf16.extend(p.to_string_lossy().encode_utf16());
        utf16.push(0);
    }
    utf16.push(0); // double-NUL terminator

    let header = DropFilesHeader {
        p_files: header_size as u32,
        pt_x: 0,
        pt_y: 0,
        f_nc: 0,
        f_wide: 1,
    };
    let mut buf = Vec::with_capacity(header_size + utf16.len() * 2);
    let hdr_bytes = unsafe {
        std::slice::from_raw_parts((&header as *const DropFilesHeader) as *const u8, header_size)
    };
    buf.extend_from_slice(hdr_bytes);
    for unit in utf16 {
        buf.extend_from_slice(&unit.to_le_bytes());
    }
    buf
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn builds_valid_utf16_cf_hdrop_buffer() {
        assert_eq!(std::mem::size_of::<DropFilesHeader>(), 20);
        let bytes = build_cf_hdrop_bytes(&[PathBuf::from(r"C:\Temp\a.txt")]);
        // 20-byte header + (13 chars + 1 NUL + 1 final NUL) * 2 = 50 bytes
        assert_eq!(bytes.len(), 50);
        assert_eq!(u32::from_le_bytes(bytes[0..4].try_into().unwrap()), 20);
        assert_eq!(i32::from_le_bytes(bytes[16..20].try_into().unwrap()), 1);
        assert_eq!(&bytes[46..50], &[0, 0, 0, 0]);
    }
}
