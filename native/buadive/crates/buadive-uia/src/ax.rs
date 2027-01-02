//! Thin helpers over the macOS Accessibility API, shared with `buadive-cursor`.
use crate::types::Rect;
use objc2_application_services::{
    AXCopyMultipleAttributeOptions, AXError, AXIsProcessTrusted, AXIsProcessTrustedWithOptions,
    AXUIElement, AXValue, AXValueType,
};
use objc2_core_foundation::{
    CFArray, CFBoolean, CFDictionary, CFRetained, CFString, CFType, CGPoint, CGSize,
};
use std::ptr::NonNull;

pub type Element = CFRetained<AXUIElement>;

pub const ACCESS_HELP: &str = "Accessibility permission is off. Open System Settings > Privacy & Security > Accessibility, enable the app running BUA Dive (your terminal when started from one), then restart it. If it is already on, it may belong to an older build: press Reset in BUA Dive under Settings > Permissions, then reopen BUA Dive and allow access again.";

/// A hung app may not hold the worker longer than this per call.
const CALL_TIMEOUT_SECS: f32 = 0.45;

unsafe extern "C" {
    // Private, but the only exact link from an accessibility window to its CGWindowID.
    fn _AXUIElementGetWindow(element: &AXUIElement, id: *mut u32) -> i32;
}

pub fn trusted() -> bool {
    unsafe { AXIsProcessTrusted() }
}

/// Shows the system permission prompt when access is missing.
pub fn request_access() -> bool {
    let key = CFString::from_static_str("AXTrustedCheckOptionPrompt");
    let options = CFDictionary::<CFString, CFBoolean>::from_slices(&[&key], &[CFBoolean::new(true)]);
    unsafe { AXIsProcessTrustedWithOptions(Some(options.as_opaque())) }
}

pub fn app(pid: i32) -> Element {
    let app = unsafe { AXUIElement::new_application(pid) };
    unsafe { app.set_messaging_timeout(CALL_TIMEOUT_SECS) };
    app
}

pub fn focused_app_pid() -> Option<i32> {
    let system = unsafe { AXUIElement::new_system_wide() };
    unsafe { system.set_messaging_timeout(CALL_TIMEOUT_SECS) };
    let app = element(&system, "AXFocusedApplication")?;
    let mut pid = 0;
    (unsafe { app.pid(NonNull::from(&mut pid)) } == AXError::Success).then_some(pid)
}

pub fn get(el: &AXUIElement, name: &str) -> Option<CFRetained<CFType>> {
    let mut out: *const CFType = std::ptr::null();
    let err = unsafe { el.copy_attribute_value(&CFString::from_str(name), NonNull::from(&mut out)) };
    if err != AXError::Success {
        return None;
    }
    // The copy rule hands us one reference.
    NonNull::new(out.cast_mut()).map(|p| unsafe { CFRetained::from_raw(p) })
}

/// Reads many attributes in one round trip. Missing ones come back as `None`-able values.
pub fn get_many(el: &AXUIElement, names: &CFArray) -> Vec<CFRetained<CFType>> {
    let mut out: *const CFArray = std::ptr::null();
    let err = unsafe {
        el.copy_multiple_attribute_values(names, AXCopyMultipleAttributeOptions(0), NonNull::from(&mut out))
    };
    if err != AXError::Success {
        return Vec::new();
    }
    NonNull::new(out.cast_mut())
        .map(|p| array_items(unsafe { CFRetained::from_raw(p) }))
        .unwrap_or_default()
}

fn array_items(array: CFRetained<CFArray>) -> Vec<CFRetained<CFType>> {
    // Every accessibility array holds CF objects.
    unsafe { CFRetained::cast_unchecked::<CFArray<CFType>>(array) }.to_vec()
}

pub fn as_element(value: CFRetained<CFType>) -> Option<Element> {
    value.downcast::<AXUIElement>().ok()
}

pub fn element(el: &AXUIElement, name: &str) -> Option<Element> {
    as_element(get(el, name)?)
}

pub fn elements(el: &AXUIElement, name: &str) -> Vec<Element> {
    get(el, name)
        .and_then(|v| v.downcast::<CFArray>().ok())
        .map(|a| array_items(a).into_iter().filter_map(as_element).collect())
        .unwrap_or_default()
}

/// Like `elements`, but never transfers more than `max` of a huge list.
pub fn elements_capped(el: &AXUIElement, name: &str, max: usize) -> Vec<Element> {
    let mut out: *const CFArray = std::ptr::null();
    let err = unsafe {
        el.copy_attribute_values(&CFString::from_str(name), 0, max as isize, NonNull::from(&mut out))
    };
    if err != AXError::Success {
        return Vec::new();
    }
    NonNull::new(out.cast_mut())
        .map(|p| array_items(unsafe { CFRetained::from_raw(p) }).into_iter().filter_map(as_element).collect())
        .unwrap_or_default()
}

pub fn as_text(value: &CFType) -> Option<String> {
    let text = value.downcast_ref::<CFString>()?.to_string();
    let text = text.trim();
    (!text.is_empty()).then(|| text.to_string())
}

pub fn text(el: &AXUIElement, name: &str) -> Option<String> {
    as_text(&*get(el, name)?)
}

pub fn flag(el: &AXUIElement, name: &str) -> Option<bool> {
    get(el, name)?.downcast_ref::<CFBoolean>().map(CFBoolean::as_bool)
}

pub fn set(el: &AXUIElement, name: &str, value: &CFType) -> bool {
    unsafe { el.set_attribute_value(&CFString::from_str(name), value) == AXError::Success }
}

pub fn set_flag(el: &AXUIElement, name: &str, value: bool) -> bool {
    set(el, name, CFBoolean::new(value))
}

pub fn perform(el: &AXUIElement, action: &str) -> AXError {
    unsafe { el.perform_action(&CFString::from_str(action)) }
}

pub fn as_point(value: &CFType) -> Option<CGPoint> {
    let mut p = CGPoint { x: 0.0, y: 0.0 };
    let value = value.downcast_ref::<AXValue>()?;
    unsafe { value.value(AXValueType::CGPoint, NonNull::from(&mut p).cast()) }.then_some(p)
}

pub fn as_size(value: &CFType) -> Option<CGSize> {
    let mut s = CGSize { width: 0.0, height: 0.0 };
    let value = value.downcast_ref::<AXValue>()?;
    unsafe { value.value(AXValueType::CGSize, NonNull::from(&mut s).cast()) }.then_some(s)
}

pub fn rect(origin: CGPoint, size: CGSize) -> Rect {
    Rect {
        left: origin.x.round() as i32,
        top: origin.y.round() as i32,
        right: (origin.x + size.width).round() as i32,
        bottom: (origin.y + size.height).round() as i32,
    }
}

pub fn window_id(el: &AXUIElement) -> Option<isize> {
    let mut id = 0u32;
    (unsafe { _AXUIElementGetWindow(el, &mut id) } == 0 && id != 0).then_some(id as isize)
}
