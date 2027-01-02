use super::SandboxState;
use anyhow::{anyhow, Result};
use objc2::rc::Retained;
use objc2::{define_class, msg_send, sel, DefinedClass, MainThreadMarker, MainThreadOnly};
use objc2_app_kit::{
    NSApplication, NSApplicationActivationPolicy, NSBackingStoreType, NSButton, NSControl,
    NSTextField, NSView, NSWindow, NSWindowStyleMask,
};
use objc2_foundation::{NSObject, NSPoint, NSRect, NSSize, NSString};
use std::cell::RefCell;
use std::path::{Path, PathBuf};

const SUBMIT: isize = 1;
const TURBO: isize = 2;
const COUNTER: isize = 3;

struct Controls {
    state: RefCell<SandboxState>,
    file: PathBuf,
    query: Retained<NSTextField>,
    status: Retained<NSTextField>,
}

define_class!(
    #[unsafe(super(NSObject))]
    #[thread_kind = MainThreadOnly]
    #[ivars = Controls]
    struct Target;

    impl Target {
        #[unsafe(method(pressed:))]
        fn pressed(&self, sender: &NSControl) {
            let c = self.ivars();
            let mut st = c.state.borrow_mut();
            match sender.tag() {
                SUBMIT => {
                    st.query_text = c.query.stringValue().to_string();
                    st.submitted_text = st.query_text.clone();
                }
                TURBO => st.turbo_enabled = sender.integerValue() != 0,
                _ => st.counter += 1,
            }
            st.status_label = st.describe();
            c.status.setStringValue(&NSString::from_str(&st.status_label));
            persist(&st, &c.file);
        }
    }
);

fn persist(st: &SandboxState, file: &Path) {
    if let Ok(json) = serde_json::to_string(st) {
        let _ = std::fs::write(file, json);
    }
}

/// Entry point invoked by `buadive sandbox-window --state-file <path>`.
pub fn run_sandbox_window_process(state_file: &Path) -> Result<()> {
    let mtm = MainThreadMarker::new().ok_or_else(|| anyhow!("sandbox window needs the main thread"))?;
    let app = NSApplication::sharedApplication(mtm);
    app.setActivationPolicy(NSApplicationActivationPolicy::Regular);

    let rect = |x: f64, y: f64, w: f64, h: f64| NSRect::new(NSPoint::new(x, y), NSSize::new(w, h));
    let window = unsafe {
        NSWindow::initWithContentRect_styleMask_backing_defer(
            NSWindow::alloc(mtm),
            rect(180.0, 500.0, 460.0, 220.0),
            NSWindowStyleMask::Titled | NSWindowStyleMask::Closable,
            NSBackingStoreType::Buffered,
            false,
        )
    };
    unsafe { window.setReleasedWhenClosed(false) };
    window.setTitle(&NSString::from_str("BUADive Sandbox Target"));

    let mut state = SandboxState { hwnd: window.windowNumber(), ..Default::default() };
    state.status_label = state.describe();
    let query = NSTextField::textFieldWithString(&NSString::from_str(""), mtm);
    let status = NSTextField::labelWithString(&NSString::from_str(&state.status_label), mtm);
    let target = Target::alloc(mtm).set_ivars(Controls {
        state: RefCell::new(state.clone()),
        file: state_file.to_path_buf(),
        query: query.clone(),
        status: status.clone(),
    });
    let target: Retained<Target> = unsafe { msg_send![super(target), init] };

    let title = NSString::from_str;
    let (submit, turbo, counter) = unsafe {
        (
            NSButton::buttonWithTitle_target_action(&title("Submit Query"), Some(&target), Some(sel!(pressed:)), mtm),
            NSButton::checkboxWithTitle_target_action(&title("Enable Turbo"), Some(&target), Some(sel!(pressed:)), mtm),
            NSButton::buttonWithTitle_target_action(&title("Increment Counter"), Some(&target), Some(sel!(pressed:)), mtm),
        )
    };
    submit.setTag(SUBMIT);
    turbo.setTag(TURBO);
    counter.setTag(COUNTER);
    let content = window.contentView().ok_or_else(|| anyhow!("sandbox window has no content view"))?;
    let views: [(&NSView, NSRect); 5] = [
        (&query, rect(20.0, 170.0, 280.0, 26.0)),
        (&submit, rect(308.0, 166.0, 132.0, 32.0)),
        (&turbo, rect(20.0, 118.0, 160.0, 28.0)),
        (&counter, rect(200.0, 116.0, 170.0, 32.0)),
        (&status, rect(20.0, 40.0, 410.0, 44.0)),
    ];
    for (view, frame) in views {
        view.setFrame(frame);
        content.addSubview(view);
    }
    window.makeKeyAndOrderFront(None);
    persist(&state, state_file);
    app.run();
    Ok(())
}
