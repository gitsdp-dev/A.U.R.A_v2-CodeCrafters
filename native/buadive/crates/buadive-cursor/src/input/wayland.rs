//! Sway, Hyprland and Niri expose per-session virtual devices. No /dev/input access.
use anyhow::{Context, Result};
use parking_lot::Mutex;
use std::{
    os::fd::{AsFd, OwnedFd},
    time::Instant,
};
use wayland_client::{
    Connection, Dispatch, EventQueue, QueueHandle, delegate_noop,
    globals::{GlobalListContents, registry_queue_init},
    protocol::{
        wl_keyboard,
        wl_pointer::{Axis, AxisSource, ButtonState},
        wl_registry, wl_seat,
    },
};
use wayland_protocols_misc::zwp_virtual_keyboard_v1::client::{
    zwp_virtual_keyboard_manager_v1::ZwpVirtualKeyboardManagerV1 as KeyboardManager,
    zwp_virtual_keyboard_v1::ZwpVirtualKeyboardV1 as Keyboard,
};
use wayland_protocols_wlr::virtual_pointer::v1::client::{
    zwlr_virtual_pointer_manager_v1::ZwlrVirtualPointerManagerV1 as PointerManager,
    zwlr_virtual_pointer_v1::ZwlrVirtualPointerV1 as Pointer,
};

#[derive(Default)]
struct State {
    keymap: Option<(OwnedFd, u32)>,
}
impl Dispatch<wl_registry::WlRegistry, GlobalListContents> for State {
    fn event(
        _: &mut Self,
        _: &wl_registry::WlRegistry,
        _: wl_registry::Event,
        _: &GlobalListContents,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }
}
impl Dispatch<wl_keyboard::WlKeyboard, ()> for State {
    fn event(
        state: &mut Self,
        _: &wl_keyboard::WlKeyboard,
        event: wl_keyboard::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let wl_keyboard::Event::Keymap { fd, size, .. } = event {
            state.keymap = Some((fd, size));
        }
    }
}
delegate_noop!(State:ignore wl_seat::WlSeat);
delegate_noop!(State:ignore PointerManager);
delegate_noop!(State:ignore KeyboardManager);
delegate_noop!(State:ignore Pointer);
delegate_noop!(State:ignore Keyboard);

struct Devices {
    queue: EventQueue<State>,
    state: State,
    mouse: Pointer,
    keys: Option<Keyboard>,
    modifiers: u32,
    start: Instant,
}
impl Devices {
    fn connect() -> Result<Self> {
        let conn = Connection::connect_to_env()?;
        let (globals, mut queue) = registry_queue_init::<State>(&conn)?;
        let handle = queue.handle();
        let seat: wl_seat::WlSeat = globals.bind(&handle, 4..=7, ())?;
        let pointers: PointerManager = globals.bind(&handle, 1..=2, ())?;
        let mouse = pointers.create_virtual_pointer(Some(&seat), &handle, ());
        let mut state = State::default();
        let keys = if let Ok(manager) = globals.bind::<KeyboardManager, _, _>(&handle, 1..=1, ()) {
            let keyboard = seat.get_keyboard(&handle, ());
            queue.roundtrip(&mut state)?;
            keyboard.release();
            // A nested/headless seat may have no physical keyboard to supply a keymap.
            let (fd, size) = match state.keymap.take() {
                Some(map) => map,
                None => {
                    use rustix::fs::{MemfdFlags, memfd_create};
                    use std::{
                        fs::File,
                        io::{Seek, Write},
                    };
                    let mut file = File::from(memfd_create("buadive-keymap", MemfdFlags::CLOEXEC)?);
                    let keymap = concat!(
                        r#"xkb_keymap {
 xkb_keycodes { include "evdev+aliases(qwerty)" };
 xkb_types { include "complete" };
 xkb_compatibility { include "complete" };
 xkb_symbols { include "pc+us+inet(evdev)" };
 };"#,
                        "\0"
                    );
                    file.write_all(keymap.as_bytes())?;
                    file.rewind()?;
                    (file.into(), keymap.len() as u32)
                }
            };
            let keys = manager.create_virtual_keyboard(&seat, &handle, ());
            keys.keymap(1, fd.as_fd(), size);
            Some(keys)
        } else {
            None
        };
        queue.roundtrip(&mut state)?;
        Ok(Self {
            queue,
            state,
            mouse,
            keys,
            modifiers: 0,
            start: Instant::now(),
        })
    }
}

pub(super) enum Event {
    Button(u32, bool),
    Key(u16, bool),
    Scroll(i32, i32),
    Relative(i32, i32),
    Absolute(i32, i32),
}
pub(super) fn send(event: Event) -> Result<bool> {
    if std::env::var_os("WAYLAND_DISPLAY").is_none()
        || (std::env::var_os("HYPRLAND_INSTANCE_SIGNATURE").is_none()
            && std::env::var_os("NIRI_SOCKET").is_none()
            && std::env::var_os("SWAYSOCK").is_none()
            && std::env::var("BUADIVE_WLR").as_deref() != Ok("1"))
    {
        return Ok(false);
    }
    static DEVICES: Mutex<Option<Devices>> = Mutex::new(None);
    let mut slot = DEVICES.lock();
    if slot.is_none() {
        *slot = Some(Devices::connect().context("Compositor lacks Wayland virtual input support")?);
    }
    let d = slot.as_mut().unwrap();
    let time = d.start.elapsed().as_millis() as u32;
    match event {
        Event::Key(code, down) => {
            let keys = d
                .keys
                .as_ref()
                .context("No Wayland virtual keyboard available")?;
            let mask = match code {
                42 | 54 => 1,
                29 | 97 => 4,
                56 => 8,
                125 | 126 => 64,
                _ => 0,
            };
            if down {
                d.modifiers |= mask
            } else {
                d.modifiers &= !mask
            }
            keys.key(time, code.into(), down as u32);
            if mask != 0 {
                keys.modifiers(d.modifiers, 0, 0, 0);
            }
        }
        Event::Button(button, down) => d.mouse.button(
            time,
            button,
            if down {
                ButtonState::Pressed
            } else {
                ButtonState::Released
            },
        ),
        Event::Scroll(axis, delta) => {
            d.mouse.axis_source(AxisSource::Wheel);
            d.mouse.axis_discrete(
                time,
                if axis == 0 {
                    Axis::VerticalScroll
                } else {
                    Axis::HorizontalScroll
                },
                10.0 * f64::from(delta),
                delta,
            );
        }
        Event::Relative(x, y) => d.mouse.motion(time, x.into(), y.into()),
        Event::Absolute(x, y) => {
            let (left, top, w, h): (i32, i32, i32, i32) =
                crate::screenshot::DESKTOP.call(serde_json::json!(["layout"]))?;
            anyhow::ensure!(
                (left..left + w).contains(&x) && (top..top + h).contains(&y),
                "Point outside desktop"
            );
            d.mouse.motion_absolute(
                time,
                (x - left) as u32,
                (y - top) as u32,
                w as u32,
                h as u32,
            );
        }
    }
    d.mouse.frame();
    d.queue.roundtrip(&mut d.state)?;
    Ok(true)
}
