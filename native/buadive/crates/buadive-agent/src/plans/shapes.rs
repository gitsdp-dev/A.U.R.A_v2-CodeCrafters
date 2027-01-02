use buadive_providers::PlannedStep;
use serde_json::json;

type Point = (i32, i32);

fn key(name: &str) -> PlannedStep {
    PlannedStep {
        tool: "hotkey".into(),
        args: json!({"keys":name}),
    }
}

fn classify(points: &[Point]) -> Option<&'static str> {
    if points.len() == 2 {
        return Some("l");
    }
    if points.first() != points.last() {
        return None;
    }
    let left = points.iter().map(|p| p.0).min()?;
    let right = points.iter().map(|p| p.0).max()?;
    let top = points.iter().map(|p| p.1).min()?;
    let bottom = points.iter().map(|p| p.1).max()?;
    if left == right || top == bottom {
        return None;
    }
    if points.len() == 5
        && [(left, top), (left, bottom), (right, top), (right, bottom)]
            .iter()
            .all(|p| points.contains(p))
        && points
            .windows(2)
            .all(|p| p[0].0 == p[1].0 || p[0].1 == p[1].1)
    {
        return Some("r");
    }
    if points.len() >= 12
        && points.iter().all(|&(x, y)| {
            let a = (2. * x as f64 - left as f64 - right as f64) / (right as f64 - left as f64);
            let b = (2. * y as f64 - top as f64 - bottom as f64) / (bottom as f64 - top as f64);
            (a * a + b * b - 1.).abs() < 0.25
        })
    {
        return Some("o");
    }
    (points.len() <= 7).then_some("l")
}

/// Draw an Excalidraw plan with native elements, choosing each shape tool again as needed.
pub fn native(steps: Vec<PlannedStep>, goal: &str) -> Vec<PlannedStep> {
    reselect_tools(native_strokes(steps, goal))
}

/// Excalidraw returns to the selection tool after each shape, so a second drag would
/// select or move things instead of drawing. Choose the shape tool again before it.
fn reselect_tools(steps: Vec<PlannedStep>) -> Vec<PlannedStep> {
    let mut out = Vec::with_capacity(steps.len());
    let mut shape: Option<PlannedStep> = None;
    let (mut used, mut locked) = (false, false);
    for step in steps {
        if step.tool == "drag" {
            if let Some(tool) = shape.as_ref().filter(|_| used && !locked) {
                out.push(tool.clone());
            }
            used = true;
        } else if let Some(choice) = tool_choice(&step) {
            match choice {
                Choice::Lock => locked = true,
                Choice::Shape => (shape, used) = (Some(step.clone()), false),
                Choice::Other => shape = None,
            }
        }
        out.push(step);
    }
    out
}

enum Choice {
    Shape,
    Other,
    Lock,
}

/// What a step does to Excalidraw's active tool, by toolbar name or shortcut key.
fn tool_choice(step: &PlannedStep) -> Option<Choice> {
    let arg = |k: &str| step.args.get(k).and_then(|v| v.as_str()).unwrap_or("").to_ascii_lowercase();
    match step.tool.as_str() {
        "click" => {
            let name = arg("name");
            match name.as_str() {
                "rectangle" | "diamond" | "ellipse" | "arrow" | "line" => Some(Choice::Shape),
                "selection" | "text" | "draw" | "eraser" => Some(Choice::Other),
                _ if name.starts_with("keep selected tool active") => Some(Choice::Lock),
                _ => None,
            }
        }
        "hotkey" => match arg("keys").as_str() {
            "2" | "3" | "4" | "5" | "6" | "r" | "d" | "o" | "a" | "l" => Some(Choice::Shape),
            "0" | "1" | "7" | "8" | "9" | "v" | "p" | "t" | "e" | "h" | "escape" => Some(Choice::Other),
            "q" => Some(Choice::Lock),
            _ => None,
        },
        _ => None,
    }
}

/// Translate geometric strokes into editable native elements. Leave organic curves to the pen.
fn native_strokes(steps: Vec<PlannedStep>, goal: &str) -> Vec<PlannedStep> {
    let low = goal.to_ascii_lowercase();
    if ["freehand", "pen tool", "pencil", "hand drawn"]
        .iter()
        .any(|s| low.contains(s))
    {
        return steps;
    }
    let mut out = Vec::new();
    for step in steps {
        if step.tool != "draw_strokes" {
            out.push(step);
            continue;
        }
        let Ok(paths) = crate::executor::parse_draw_strokes_args(&step.args) else {
            out.push(step);
            continue;
        };
        if paths.len() > 64 || !paths.iter().any(|p| classify(p).is_some()) {
            out.push(step);
            continue;
        }
        out.push(key("escape"));
        for path in paths {
            let Some(tool) = classify(&path) else {
                out.push(key("p"));
                out.push(PlannedStep {
                    tool: "draw_strokes".into(),
                    args: json!({"strokes":[path],"smooth":step.args["smooth"]}),
                });
                continue;
            };
            let mut drag = |from: Point, to: Point| {
                if from == to {
                    return;
                }
                out.push(key(tool));
                out.push(PlannedStep{tool:"drag".into(),args:json!({"from_x":from.0,"from_y":from.1,"to_x":to.0,"to_y":to.1,"steps":5,"step_ms":4,"hold_ms":18})});
            };
            if tool == "l" {
                for edge in path.windows(2) {
                    drag(edge[0], edge[1]);
                }
            } else {
                let x = path.iter().map(|p| p.0);
                let y = path.iter().map(|p| p.1);
                drag(
                    (x.clone().min().unwrap(), y.clone().min().unwrap()),
                    (x.max().unwrap(), y.max().unwrap()),
                );
            }
        }
        out.push(key("escape"));
    }
    out
}

#[test]
fn a_shape_tool_is_chosen_again_before_each_drag() {
    let step = |tool: &str, args| PlannedStep { tool: tool.into(), args };
    let drag = || step("drag", json!({"from_x":1,"from_y":1,"to_x":9,"to_y":9}));
    let tools = |steps: Vec<PlannedStep>| {
        native(steps, "draw boxes").iter().map(|s| format!("{}{}", s.tool, s.args.get("name").or_else(|| s.args.get("keys")).and_then(|v| v.as_str()).unwrap_or(""))).collect::<Vec<_>>()
    };
    let plan = vec![step("click", json!({"name":"Rectangle"})), drag(), drag(), step("hotkey", json!({"keys":"8"})), step("click", json!({"x":5,"y":5})), step("hotkey", json!({"keys":"escape"})), drag()];
    assert_eq!(tools(plan), ["clickRectangle", "drag", "clickRectangle", "drag", "hotkey8", "click", "hotkeyescape", "drag"]);
    let locked = vec![step("hotkey", json!({"keys":"q"})), step("hotkey", json!({"keys":"2"})), drag(), drag()];
    assert_eq!(tools(locked), ["hotkeyq", "hotkey2", "drag", "drag"]);
}

#[test]
fn native_geometry_and_pen_override() {
    let plan = || {
        vec![PlannedStep {
            tool: "draw_strokes".into(),
            args: json!({"strokes":[[[0,0],[80,0],[80,60],[0,60],[0,0]],[[0,0],[40,-20],[80,0],[0,0]]],"shapes":[{"type":"circle","cx":15,"cy":20,"rx":10,"ry":10}]}),
        }]
    };
    let built = native(plan(), "draw a building");
    assert_eq!(built.iter().filter(|a| a.tool == "drag").count(), 5);
    assert_eq!(native(plan(), "use the pen tool").len(), 1);
}
