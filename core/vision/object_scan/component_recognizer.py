"""Component function knowledge, safety guidance, and Mode B educational internals."""

from __future__ import annotations

from core.vision.object_scan.models import (
    DetectedComponent,
    InternalLayer,
    InternalStructureGuide,
)

# Concise fallback descriptions used only when a model omits the function text.
_COMMON_FUNCTIONS: dict[str, str] = {
    "resistor": "Limits electrical current and divides voltage within a circuit.",
    "capacitor": "Stores electrical charge temporarily for filtering, decoupling, and smoothing voltage.",
    "electrolytic capacitor": "Polarised capacitor that provides bulk energy storage and low-frequency filtering.",
    "ceramic capacitor": "Non-polarised capacitor commonly used for high-frequency decoupling and noise suppression.",
    "diode": "Allows electrical current to flow predominantly in one direction.",
    "led": "Light-emitting diode that produces light when forward-biased.",
    "transistor": "Semiconductor device used for switching or amplifying electronic signals.",
    "mosfet": "Voltage-controlled transistor widely used for efficient power switching.",
    "integrated circuit": "Miniaturised electronic circuit performing processing, timing, regulation, or logic tasks.",
    "voltage regulator": "Maintains a stable output voltage despite variations in input voltage or load.",
    "inductor": "Stores energy in a magnetic field to filter current changes or convert power.",
    "connector": "Provides a detachable electrical or signal interface between boards or cables.",
    "switch": "Manually opens or closes an electrical circuit path.",
    "relay": "Electromechanically or electronically switches a separate circuit using a low-power control signal.",
    "crystal": "Provides a precise clock frequency reference for microcontrollers and timing circuits.",
    "oscillator": "Generates a periodic clock or signal waveform.",
    "fuse": "Sacrificial overcurrent protection element that opens if current exceeds its rating.",
    "motor": "Converts electrical energy into mechanical rotational motion.",
    "gear": "Transmits torque and alters rotational speed or direction between shafts.",
    "bearing": "Reduces friction and supports radial or axial loads on a rotating shaft.",
    "shaft": "Transmits rotational power and torque between mechanical assemblies.",
    "fan": "Moves air to dissipate heat from electronic or mechanical components.",
    "spring": "Stores and releases mechanical energy or applies controlled tension/compression.",
    "belt": "Transfers rotational motion flexibly between pulleys.",
    "pulley": "Guides a belt or cable to transmit torque or change mechanical advantage.",
    "fastener": "Mechanically secures parts together (screw, bolt, nut, or clip).",
    "battery": "Stores chemical energy and supplies direct-current (DC) electrical power.",
    "heat sink": "Dissipates thermal energy from power semiconductors or processors into the air.",
    "transformer": "Transfers electrical energy magnetically between circuits to step voltage up or down.",
}

_SAFETY_WARNING_DEFAULT = (
    "Educational visual inspection only — not a certified electrical measurement instrument. "
    "Do not open powered enclosures, touch exposed conductors, or probe live circuits."
)

# Mode B — Educational typical internal architecture templates (never live scan claims).
_INTERNAL_TEMPLATES: dict[str, tuple[str, list[InternalLayer]]] = {
    "remote": (
        "Typical infrared/RF handheld remote control internal construction.",
        [
            InternalLayer("IR / RF Emitter Assembly", "Transmits encoded command pulses toward the receiver.", 0, ["Driven by IC"], ["940 nm IR LED", "Front translucent lens", "Optional RF antenna trace"]),
            InternalLayer("Silicone Keypad & Conductive Pads", "Bridges PCB contact fingers when a button is pressed.", 1, ["Presses PCB matrix"], ["Elastomer button dome", "Carbon-ink contact pills"]),
            InternalLayer("Single-Sided Control PCB", "Houses button matrix, encoder chip, and power decoupling.", 2, ["Links Keypad to Emitter"], ["Encoder/MCU IC", "Ceramic resonator", "Filter capacitor", "Driver transistor"]),
            InternalLayer("Power Bay & Springs", "Supplies low-voltage DC power (typically 1.5–3 V).", 3, ["Powers PCB"], ["AAA/AA battery terminals", "Nickel-plated coil springs", "Reverse-polarity guards"]),
            InternalLayer("ABS Outer Shell", "Insulates electronics and holds keypad alignment.", 4, ["External enclosure"], ["Snap-fit halves", "Battery door latch"]),
        ],
    ),
    "headphone": (
        "Typical over-ear headphones internal acoustic and electronic architecture.",
        [
            InternalLayer("Acoustic Driver Unit", "Converts electrical audio signals into sound pressure waves.", 0, ["Faces ear cup"], ["Voice coil", "Permanent magnet", "Mylar/composite diaphragm"]),
            InternalLayer("Ear Cushion & Baffle", "Seals acoustic chamber and tunes bass response.", 1, ["Couples to listener"], ["Memory foam ring", "Damping mesh", "Acoustic port"]),
            InternalLayer("Audio Control PCB (Wireless)", "Handles Bluetooth decoding, DAC, and optional ANC.", 2, ["Drives speaker coil"], ["Bluetooth SoC", "Class-AB/D amp", "MEMS microphones"]),
            InternalLayer("Lithium Battery Cell (Wireless)", "Provides portable power for wireless electronics.", 3, ["Powers PCB"], ["Pouch Li-Po cell", "Protection circuit"]),
            InternalLayer("Headband & Hinge Frame", "Distributes clamping force and carries cross-cup wiring.", 4, ["Structural link"], ["Spring-steel slider", "Swivel yoke", "Internal L/R wire"]),
        ],
    ),
    "phone": (
        "Typical smartphone layered internal architecture.",
        [
            InternalLayer("Display & Touch Glass", "Renders image and senses capacitive touch input.", 0, ["Mainboard flex"], ["Cover glass", "OLED/LCD panel", "Touch digitiser"]),
            InternalLayer("Logic Board (SoC & Memory)", "Executes OS, RF communication, and sensor processing.", 1, ["Connects all modules"], ["Application processor", "LPDDR/UFS memory", "PMIC", "RF transceivers"]),
            InternalLayer("Camera & Sensor Modules", "Captures optical images and motion/proximity telemetry.", 2, ["CSI flex cable"], ["Stacked CMOS sensor", "Lens barrel", "VCM focus actuator"]),
            InternalLayer("Rechargeable Battery Pack", "High-density Li-ion pouch powering the handset.", 3, ["Power rail"], ["Li-ion pouch cell", "BMS flex strip", "Thermal graphite sheet"]),
            InternalLayer("Frame, Speakers & Charging Port", "Structural chassis with acoustic and I/O subsystems.", 4, ["External interface"], ["Aluminium/titanium mid-frame", "USB-C port", "Haptic motor", "Speaker box"]),
        ],
    ),
    "laptop": (
        "Typical laptop internal subsystem architecture.",
        [
            InternalLayer("Display Lid & eDP Cable", "High-resolution panel with integrated webcam and Wi-Fi antennas.", 0, ["Hinge routing"], ["LCD/OLED panel", "eDP ribbon", "Webcam module", "Antenna wires"]),
            InternalLayer("Mainboard & Thermal Cooling", "Processes workloads and dissipates heat via heatpipes.", 1, ["Exhaust vents"], ["CPU/GPU dies", "VRMs", "Copper heatpipes", "Centrifugal fan"]),
            InternalLayer("Memory & Storage Bays", "Volatile RAM and non-volatile SSD storage.", 2, ["High-speed buses"], ["SO-DIMM / soldered RAM", "M.2 NVMe SSD"]),
            InternalLayer("Battery Pack & Power Delivery", "Supplies portable DC power and negotiates charging.", 3, ["USB-C / barrel in"], ["Multi-cell Li-ion pack", "Charger IC"]),
            InternalLayer("Input Deck & I/O Chassis", "Keyboard matrix, trackpad, speakers, and external ports.", 4, ["User interaction"], ["Scissor keypad", "Capacitive trackpad", "USB/HDMI ports"]),
        ],
    ),
    "mouse": (
        "Typical optical computer mouse internal assembly.",
        [
            InternalLayer("Primary Button Switches", "Registers tactile left/right/middle click inputs.", 0, ["Control MCU"], ["Micro-switches", "Scroll-wheel encoder"]),
            InternalLayer("Optical Tracking Sensor", "Captures rapid surface micro-images to measure movement.", 1, ["Bottom aperture"], ["IR/LED illumination", "CMOS optical sensor", "Prism lens"]),
            InternalLayer("Main PCB & Controller IC", "Processes click events, CPI scaling, and USB/wireless link.", 2, ["Host connection"], ["MCU / RF SoC", "SMD resistors & caps"]),
            InternalLayer("Power / Cable Subsystem", "Connects USB cable or AA/Li-Po battery cell.", 3, ["Powers PCB"], ["USB flex header / battery bay", "Power slide switch"]),
        ],
    ),
    "motor": (
        "Typical brushed DC electric motor architecture converting electrical power to rotation.",
        [
            InternalLayer("Outer Housing & Mounting Frame", "Protects internal assemblies and aligns bearings.", 0, ["Supports Stator"], ["Steel/aluminium casing", "Cooling vents", "Mounting holes"]),
            InternalLayer("Stator (Stationary Field)", "Produces a steady magnetic field around the rotor.", 1, ["Magnetic flux to Rotor"], ["Permanent magnets or field windings"]),
            InternalLayer("Rotor / Armature", "Rotates under electromagnetic force to produce torque.", 2, ["Drives Output Shaft"], ["Laminated iron core", "Copper coil windings"]),
            InternalLayer("Commutator & Brushes", "Switches coil current polarity as the rotor turns (brushed DC).", 3, ["Connects Power Terminals to Rotor"], ["Segmented copper ring", "Carbon brushes", "Brush springs"]),
            InternalLayer("Bearings & Output Shaft", "Carries mechanical load and delivers torque externally.", 4, ["External mechanical load"], ["Ball/sleeve bearings", "Hardened steel shaft"]),
        ],
    ),
    "battery": (
        "Typical sealed rechargeable cell architecture storing chemical energy as DC power.",
        [
            InternalLayer("Outer Protective Shell", "Seals internal chemistry and provides mechanical safety.", 0, ["Houses Cell Core"], ["Insulating sleeve", "Metal can", "Safety vent cap"]),
            InternalLayer("Positive Electrode (Cathode)", "Accepts electrons during discharge.", 1, ["Via Electrolyte to Anode"], ["Metal oxide coating", "Aluminium foil collector"]),
            InternalLayer("Porous Separator & Electrolyte", "Allows ion transfer while preventing electrode short-circuits.", 2, ["Separates Cathode & Anode"], ["Microporous polymer film", "Ion-conducting electrolyte"]),
            InternalLayer("Negative Electrode (Anode)", "Releases electrons to the external circuit during discharge.", 3, ["External Load"], ["Graphite/carbon layer", "Copper foil collector"]),
            InternalLayer("Protection Circuit (Pack-level)", "Common in lithium packs to manage overcharge/overcurrent.", 4, ["Output Terminals"], ["Protection IC", "MOSFET switches", "Thermistor"]),
        ],
    ),
    "power supply": (
        "Typical switched-mode power supply (SMPS) stage architecture (conceptual).",
        [
            InternalLayer("Input Protection & EMI Filter", "Suppresses electrical noise and limits surge/fault current.", 0, ["Rectifier Stage"], ["Fuse", "MOV/varistor", "Common-mode choke", "X/Y capacitors"]),
            InternalLayer("Input Rectification & Bulk Filtering", "Converts incoming AC to high-voltage smoothed DC.", 1, ["Switching Stage"], ["Bridge rectifier", "Bulk electrolytic capacitor"]),
            InternalLayer("High-Frequency Switching & Isolation", "Chops DC at high frequency across a compact transformer.", 2, ["Output Rectification"], ["PWM controller IC", "Power MOSFET", "Switching transformer"]),
            InternalLayer("Secondary Rectification & Output Filter", "Produces low-voltage DC and smooths switching ripple.", 3, ["DC Output"], ["Schottky/fast diodes", "Output inductors", "Low-ESR capacitors"]),
            InternalLayer("Feedback & Regulation Loop", "Monitors output voltage across an isolated barrier to keep it steady.", 4, ["Controls PWM IC"], ["Optocoupler", "Voltage reference IC"]),
        ],
    ),
    "circuit board": (
        "Typical multi-layer printed circuit board (PCB) construction.",
        [
            InternalLayer("Solder Mask & Silkscreen", "Insulates outer traces and prints component labels/polarity.", 0, ["Covers Top/Bottom Copper"], ["Protective polymer coating", "Reference designators"]),
            InternalLayer("Signal Copper Layers", "Routes electrical signals between mounted components.", 1, ["Connected via Vias"], ["Etched copper traces", "Component pads"]),
            InternalLayer("Power & Ground Planes", "Distributes steady power and provides low-impedance return paths.", 2, ["Decoupled by Capacitors"], ["Solid copper planes", "Thermal reliefs"]),
            InternalLayer("Dielectric Substrate Core", "Provides rigid insulation separating copper layers.", 3, ["Structural support"], ["FR-4 fibreglass epoxy core"]),
            InternalLayer("Plated Through-Hole Vias", "Links signals and power vertically across PCB layers.", 4, ["Interconnects all layers"], ["Copper-plated drilled barrels"]),
        ],
    ),
    "motherboard": (
        "Typical computer motherboard functional block architecture.",
        [
            InternalLayer("Power Delivery (VRM)", "Steps PSU rails down to stable low voltages for CPU/memory.", 0, ["CPU & RAM"], ["Chokes/inductors", "MOSFET phases", "Solid capacitors"]),
            InternalLayer("CPU Socket & Memory Bus", "Direct high-speed lanes connecting processor and system RAM.", 1, ["Chipset & Expansion"], ["CPU socket", "DIMM slots", "Matched trace pairs"]),
            InternalLayer("Chipset / PCH", "Coordinates storage, USB, networking, and audio peripherals.", 2, ["I/O Headers"], ["Controller silicon", "Heat sink"]),
            InternalLayer("Expansion & Storage Buses", "Provides modular connectivity for cards and SSDs.", 3, ["Add-in hardware"], ["PCIe slots", "M.2 sockets", "SATA headers"]),
            InternalLayer("Firmware & Clocking", "Initialises hardware during boot and keeps bus timing.", 4, ["Platform startup"], ["UEFI/BIOS flash chip", "RTC coin-cell circuit", "Crystals"]),
        ],
    ),
    "relay": (
        "Typical electromechanical relay internal assembly.",
        [
            InternalLayer("Control Coil", "Generates a magnetic field when energised by a low-power signal.", 0, ["Attracts Armature"], ["Fine enamelled copper winding", "Iron core"]),
            InternalLayer("Hinged Armature & Return Spring", "Moves mechanically when energised and resets when off.", 1, ["Actuates Contacts"], ["Pivot plate", "Tension spring"]),
            InternalLayer("Isolated Switching Contacts", "Opens or closes the separate load circuit without electrical coupling.", 2, ["Load Terminals"], ["Common, NO, and NC contacts"]),
            InternalLayer("Insulating Enclosure", "Separates control and load paths and shields against dust.", 3, ["External pins"], ["Moulded plastic housing"]),
        ],
    ),
    "capacitor": (
        "Typical electrolytic capacitor internal construction.",
        [
            InternalLayer("Outer Aluminium Can & Sleeve", "Protects the wound foil element and displays printed ratings.", 0, ["Polarity stripe & vent"], ["Insulating shrink sleeve", "Pressure-relief score"]),
            InternalLayer("Anode & Cathode Foil Layers", "Conductive plates separated by a thin dielectric oxide layer.", 1, ["Stores electric field"], ["Etched aluminium foils", "Oxide dielectric"]),
            InternalLayer("Electrolyte-Soaked Separator", "Increases effective capacitance and maintains ion contact.", 2, ["Between foils"], ["Absorbent paper separator", "Liquid/solid electrolyte"]),
            InternalLayer("Lead Wires & Rubber Seal", "Provides polarised electrical connection and prevents drying.", 3, ["PCB pads"], ["Longer (+) / shorter (-) leads", "Elastomer bung"]),
        ],
    ),
}


def ensure_component_function(comp: DetectedComponent) -> DetectedComponent:
    """Populate a concise factual function description if missing."""
    if comp.function and comp.function.strip():
        return comp
    low = comp.name.strip().lower()
    for key, desc in _COMMON_FUNCTIONS.items():
        if key in low:
            comp.function = desc
            return comp
    comp.function = "Visible sub-component of the scanned assembly."
    return comp


def build_safety_notes(object_name: str, category: str, existing: list[str] | None = None) -> list[str]:
    """Attach clear, non-alarmist electrical/mechanical safety reminders."""
    notes = list(existing or [])
    if not any("certified electrical measurement" in n.lower() for n in notes):
        notes.insert(0, _SAFETY_WARNING_DEFAULT)

    combined = f"{object_name} {category}".lower()
    if any(k in combined for k in ("power supply", "psu", "mains", "ac ", "appliance", "capacitor", "battery")):
        extra = (
            "Capacitors, batteries, and power supplies can retain hazardous stored energy "
            "even when unplugged. Keep enclosures closed."
        )
        if not any("stored energy" in n.lower() for n in notes):
            notes.append(extra)
    return notes[:4]


def get_educational_internal_structure(object_name: str) -> InternalStructureGuide | None:
    """Return a clearly labeled Mode B template matching *object_name*, if available."""
    low = str(object_name or "").strip().lower()
    if not low:
        return None
    for key, (summary, layers) in _INTERNAL_TEMPLATES.items():
        if key in low:
            return InternalStructureGuide(
                object_name=object_name,
                summary=summary,
                layers=list(layers),
                source="template",
            )
    if any(k in low for k in ("headset", "earcup", "earphone", "earbud", "headphone")):
        summary, layers = _INTERNAL_TEMPLATES["headphone"]
        return InternalStructureGuide(object_name=object_name, summary=summary, layers=list(layers), source="template")
    if any(k in low for k in ("smartphone", "iphone", "android", "mobile", "phone")):
        summary, layers = _INTERNAL_TEMPLATES["phone"]
        return InternalStructureGuide(object_name=object_name, summary=summary, layers=list(layers), source="template")
    if any(k in low for k in ("controller", "remote", "gamepad", "joystick")):
        summary, layers = _INTERNAL_TEMPLATES["remote"]
        return InternalStructureGuide(object_name=object_name, summary=summary, layers=list(layers), source="template")
    if any(k in low for k in ("notebook", "macbook", "laptop", "ultrabook")):
        summary, layers = _INTERNAL_TEMPLATES["laptop"]
        return InternalStructureGuide(object_name=object_name, summary=summary, layers=list(layers), source="template")
    if any(k in low for k in ("pcb", "board", "arduino", "raspberry", "esp32", "electronics", "module")):
        summary, layers = _INTERNAL_TEMPLATES["circuit board"]
        return InternalStructureGuide(
            object_name=object_name,
            summary=summary,
            layers=list(layers),
            source="template",
        )
    if any(k in low for k in ("charger", "adapter", "smps", "psu", "converter")):
        summary, layers = _INTERNAL_TEMPLATES["power supply"]
        return InternalStructureGuide(
            object_name=object_name,
            summary=summary,
            layers=list(layers),
            source="template",
        )
    if any(k in low for k in ("cell", "pack", "li-ion", "lipo")):
        summary, layers = _INTERNAL_TEMPLATES["battery"]
        return InternalStructureGuide(
            object_name=object_name,
            summary=summary,
            layers=list(layers),
            source="template",
        )
    if any(k in low for k in ("fan", "actuator", "servo", "pump", "drill")):
        summary, layers = _INTERNAL_TEMPLATES["motor"]
        return InternalStructureGuide(
            object_name=object_name,
            summary=summary,
            layers=list(layers),
            source="template",
        )
    return None
