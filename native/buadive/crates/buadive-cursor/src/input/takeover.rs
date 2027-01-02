use super::{POINTER_TAKEOVER, platform::DIVE_EVENT_TAG};
use buadive_core::SteeringHub;
use objc2_core_foundation::{CFMachPort, CFRunLoop, kCFRunLoopDefaultMode};
use objc2_core_graphics::{
    CGEvent, CGEventField, CGEventFlags, CGEventTapLocation, CGEventTapOptions, CGEventTapPlacement,
    CGEventTapProxy, CGEventType, CGPreflightListenEventAccess, CGRequestListenEventAccess,
};
use std::{ffi::c_void, ptr::NonNull, sync::atomic::Ordering, thread, time::Duration};

struct Listener {
    hub: SteeringHub,
    enabled: Box<dyn Fn() -> bool + Send>,
    is_mic_shortcut: Box<dyn Fn(u32, u32) -> bool + Send>,
}

const TAKEOVER_EVENTS: [CGEventType; 5] = [
    CGEventType::KeyDown,
    CGEventType::LeftMouseDown,
    CGEventType::RightMouseDown,
    CGEventType::OtherMouseDown,
    CGEventType::ScrollWheel,
];

unsafe extern "C-unwind" fn on_input(
    _: CGEventTapProxy,
    kind: CGEventType,
    event: NonNull<CGEvent>,
    context: *mut c_void,
) -> *mut CGEvent {
    if !TAKEOVER_EVENTS.contains(&kind) {
        return event.as_ptr();
    }
    // Both pointers belong to the active tap callback on this thread.
    let listener = unsafe { &*context.cast::<Listener>() };
    let input = unsafe { event.as_ref() };
    if CGEvent::integer_value_field(Some(input), CGEventField::EventSourceUserData)
        != DIVE_EVENT_TAG
        && super::confirm_dialog_hwnd() == 0
        && (listener.enabled)()
        && (kind != CGEventType::KeyDown || !ignore_key_down(listener, input))
    {
        request_takeover(&listener.hub);
    }
    event.as_ptr()
}

fn ignore_key_down(listener: &Listener, event: &CGEvent) -> bool {
    if CGEvent::integer_value_field(Some(event), CGEventField::KeyboardEventAutorepeat) != 0 {
        return true;
    }
    let code = CGEvent::integer_value_field(Some(event), CGEventField::KeyboardEventKeycode) as u32;
    let flags = CGEvent::flags(Some(event));
    // Rune registers shortcuts with Carbon modifier bits.
    let modifiers = [
        (CGEventFlags::MaskCommand, 1 << 8),
        (CGEventFlags::MaskShift, 1 << 9),
        (CGEventFlags::MaskAlternate, 1 << 11),
        (CGEventFlags::MaskControl, 1 << 12),
    ].into_iter().filter(|(flag, _)| flags.contains(*flag)).map(|(_, bit)| bit).sum();
    (listener.is_mic_shortcut)(code, modifiers)
}

pub fn request_takeover(hub: &SteeringHub) {
    if hub.request_takeover() {
        POINTER_TAKEOVER.fetch_add(1, Ordering::AcqRel);
    }
}

pub fn request_takeover_access() {
    if !CGPreflightListenEventAccess() {
        CGRequestListenEventAccess();
    }
}

/// Owns a passive event tap on a dedicated run loop for the app lifetime.
pub fn start_takeover_listener(
    hub: SteeringHub,
    enabled: impl Fn() -> bool + Send + 'static,
    is_mic_shortcut: impl Fn(u32, u32) -> bool + Send + 'static,
) -> std::io::Result<()> {
    thread::Builder::new()
        .name("human-takeover".into())
        .spawn(move || {
            let mut listener = Listener {
                hub,
                enabled: Box::new(enabled),
                is_mic_shortcut: Box::new(is_mic_shortcut),
            };
            let Some(run_loop) = CFRunLoop::current() else {
                return;
            };
            let Some(mode) = (unsafe { kCFRunLoopDefaultMode }) else {
                return;
            };
            let events = TAKEOVER_EVENTS
                .iter()
                .fold(0, |mask, kind| mask | (1u64 << kind.0));
            loop {
                if (listener.enabled)() && CGPreflightListenEventAccess() {
                    // The listener outlives the tap, and the callback is confined to this run loop.
                    let tap = unsafe {
                        CGEvent::tap_create(
                            CGEventTapLocation::SessionEventTap,
                            CGEventTapPlacement::HeadInsertEventTap,
                            CGEventTapOptions::ListenOnly,
                            events,
                            Some(on_input),
                            (&mut listener as *mut Listener).cast(),
                        )
                    };
                    if let Some(tap) = tap
                        && let Some(source) = CFMachPort::new_run_loop_source(None, Some(&tap), 0)
                    {
                        run_loop.add_source(Some(&source), Some(mode));
                        while (listener.enabled)() && CGPreflightListenEventAccess() {
                            if !CGEvent::tap_is_enabled(&tap) {
                                CGEvent::tap_enable(&tap, true);
                            }
                            CFRunLoop::run_in_mode(Some(mode), 1.0, false);
                        }
                        run_loop.remove_source(Some(&source), Some(mode));
                    }
                }
                thread::sleep(Duration::from_secs(1));
            }
        })
        .map(|_| ())
}
