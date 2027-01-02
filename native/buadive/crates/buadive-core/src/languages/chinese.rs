// not Bend: upstream Rust local command matcher, without transcript conversion.
//! Chinese command phrases, mapped onto the English ones the local matchers already
//! know, plus Chinese control labels that send, publish, buy, transfer money, or delete.
//!
//! Every function ignores text without Han characters (or containing Japanese kana), so English
//! and other languages take the exact same path as before. Only local matchers use the result;
//! the model always receives the user's own words.

use crate::app_command::AppCommand;

/// Phrases that mean the same thing as a whole normalized utterance.
const PHRASES: &[(&str, &[&str])] = &[
    (
        "stop",
        &[
            "停止", "停", "停下", "停下来", "别动", "别动了", "住手", "够了", "好了停",
            "停一下", "别画了", "别写了", "别点了", "别打了", "停止操作", "停止运行",
        ],
    ),
    ("cancel", &["取消", "取消操作", "中止"]),
    (
        "stop everything",
        &["全部停止", "停止全部", "全部取消", "取消全部", "全都停", "全都停下来", "全部中止"],
    ),
    (
        "wait",
        &[
            "等一下", "等等", "等一会", "等一会儿", "稍等", "稍等一下", "先等等",
            "暂停一下", "等我一下",
        ],
    ),
    (
        "scratch that",
        &["算了", "取消这个", "不用了", "忘了吧", "当我没说", "先算了", "取消刚才的"],
    ),
    ("never mind", &["算了吧", "没关系", "没事了", "不用管了", "没事"]),
    ("cancel previous task", &["取消上一个任务", "取消刚才的任务", "取消上个任务"]),
    ("cancel first task", &["取消第一个任务"]),
    ("continue", &["继续", "继续吧", "继续做", "往下做"]),
    ("yes", &["是的", "对", "对的", "没错"]),
    ("no", &["不", "不是", "不对"]),
    ("okay", &["好的", "好", "可以", "行", "没问题"]),
    ("go back", &["返回", "后退", "上一页", "返回上一页", "退回上一页"]),
    ("go forward", &["前进", "下一页", "前进一页"]),
    ("refresh page", &["刷新", "刷新页面", "刷新一下", "重新加载", "重新加载页面"]),
    (
        "close tab",
        &["关闭标签页", "关掉标签页", "关闭当前标签页", "关掉当前标签页", "关闭这个标签页", "关掉这个标签"],
    ),
    ("new tab", &["新建标签页", "打开新标签页", "开个新标签页", "新标签页"]),
    ("next tab", &["下一个标签页", "下个标签页", "切到下一个标签页", "切换下一个标签页"]),
    ("previous tab", &["上一个标签页", "上个标签页", "切到上一个标签页", "切换上一个标签页"]),
    ("reopen closed tab", &["恢复关闭的标签页", "重新打开关闭的标签页", "恢复刚才的标签页"]),
    ("undo", &["撤销", "撤销上一步", "撤回"]),
    ("redo", &["重做", "恢复上一步"]),
    ("copy", &["复制", "复制一下", "复制这个", "复制选中内容"]),
    ("paste", &["粘贴", "粘贴一下", "粘贴到这里", "贴到这里"]),
    ("cut", &["剪切", "剪切这个"]),
    ("select all", &["全选", "选中全部", "选择全部"]),
    ("save", &["保存", "保存文件", "保存一下", "保存文档"]),
    ("zoom in", &["放大", "放大页面", "放大一点"]),
    ("zoom out", &["缩小", "缩小页面", "缩小一点"]),
    ("reset zoom", &["重置缩放", "恢复默认大小", "恢复正常大小", "恢复原大小"]),
    ("find on page", &["页面内查找", "在页面中查找", "页内查找"]),
    ("press enter", &["按回车", "按回车键", "回车", "敲回车"]),
    ("press escape", &["按esc", "按退出键"]),
    (
        "volume up",
        &["调大音量", "增大音量", "音量加大", "声音大一点", "声音调大", "大声一点"],
    ),
    (
        "volume down",
        &["调小音量", "减小音量", "音量减小", "声音小一点", "声音调小", "小声一点"],
    ),
    ("mute", &["静音", "关掉声音", "关闭声音"]),
    ("unmute", &["取消静音", "打开声音", "恢复声音"]),
    ("pause", &["暂停播放", "暂停视频", "暂停音乐"]),
    ("play", &["继续播放", "开始播放", "播放视频", "播放音乐"]),
    ("fullscreen", &["全屏", "进入全屏", "全屏显示"]),
    ("exit fullscreen", &["退出全屏", "取消全屏"]),
    ("next track", &["下一首", "下一曲", "切歌", "下一个视频"]),
    ("previous track", &["上一首", "上一曲", "上一个视频"]),
    ("minimize window", &["最小化", "最小化窗口"]),
    ("maximize window", &["最大化", "最大化窗口"]),
    ("page down", &["向下翻页", "往下翻页"]),
    ("page up", &["向上翻页", "往上翻页"]),
    (
        "scroll down",
        &[
            "往下滑", "向下滑", "往下滚", "向下滚", "向下滚动", "往下滚动", "往下翻", "向下翻",
            "继续往下滑", "再往下滑", "往下拉",
        ],
    ),
    (
        "scroll down a bit",
        &[
            "往下滑一点", "向下滑一点", "稍微往下滑", "往下滚一点", "向下滚动一点",
            "稍微向下滚动", "再往下滑一点",
        ],
    ),
    (
        "scroll up",
        &[
            "往上滑", "向上滑", "往上滚", "向上滚", "向上滚动", "往上滚动", "往上翻", "向上翻",
            "继续往上滑", "再往上滑", "往上拉",
        ],
    ),
    (
        "scroll up a bit",
        &[
            "往上滑一点", "向上滑一点", "稍微往上滑", "往上滚一点", "向上滚动一点",
            "稍微向上滚动", "再往上滑一点",
        ],
    ),
    ("scroll left", &["往左滑", "向左滑", "向左滚动", "往左滚"]),
    ("scroll right", &["往右滑", "向右滑", "向右滚动", "往右滚"]),
    (
        "scroll to the top",
        &["回到顶部", "滚到顶部", "滑到顶部", "滑到最上面", "回到最上面", "拉到顶部"],
    ),
    (
        "scroll to the bottom",
        &["滑到底部", "滚到底部", "拉到底部", "滑到最下面", "滚到最下面", "拉到最下面"],
    ),
];

const OPEN_VERBS: &[&str] = &["帮我打开", "请打开", "打开", "启动", "运行", "进入", "前往"];
const RETURN_VERBS: &[&str] = &["回到", "切回", "切回到", "切换到", "转到"];

const TARGETS: &[(&str, &[&str])] = &[
    ("calculator", &["计算器"]),
    ("notepad", &["记事本", "备忘录"]),
    ("explorer", &["访达", "文件管理器", "文件资源管理器", "资源管理器"]),
    ("settings", &["设置", "系统设置", "偏好设置", "系统偏好设置"]),
    ("terminal", &["终端", "命令行", "命令提示符"]),
    ("paint", &["画图", "画板"]),
    ("browser", &["浏览器", "谷歌浏览器", "chrome浏览器"]),
    ("downloads", &["下载", "下载文件夹", "下载目录"]),
    ("documents", &["文档", "文档文件夹", "文稿"]),
    ("desktop", &["桌面"]),
    ("pictures", &["图片", "图片文件夹", "照片"]),
    ("videos", &["视频", "视频文件夹"]),
    ("music", &["音乐", "音乐文件夹"]),
    ("youtube", &["油管", "youtube"]),
    ("google", &["谷歌", "google"]),
    ("google docs", &["谷歌文档", "google docs"]),
    ("google sheets", &["谷歌表格", "google sheets"]),
    ("google slides", &["谷歌幻灯片", "google slides"]),
    ("google drive", &["谷歌云盘", "google drive"]),
    ("google calendar", &["谷歌日历", "google calendar"]),
    ("google maps", &["谷歌地图", "google maps"]),
    ("gmail", &["gmail", "谷歌邮箱"]),
    ("github", &["github"]),
    ("wikipedia", &["维基百科", "wikipedia"]),
    ("wechat", &["微信"]),
    ("x", &["推特", "twitter", "x"]),
];

/// Polite prefixes stripped before command matching (longer first).
const LEADING_FILLERS: &[&str] = &[
    "麻烦帮我", "请问能帮我", "能不能帮我", "可以帮我", "请帮我", "帮我", "麻烦你", "麻烦",
    "请问", "请", "那个", "嗯", "呃", "诶", "哎", "好的", "好吧", "行", "那", "现在", "赶紧",
    "快点", "快", "先",
];

/// Polite suffixes stripped before command matching.
const TRAILING_FILLERS: &[&str] = &["一下吧", "一下", "吧", "啊", "呀", "呢", "谢谢", "谢谢你", "好吗"];

/// Openings that decide how the rest of the sentence relates to the running task. Longer ones first.
const LEADS: &[(&str, &str)] = &[
    ("等它加载的时候", "while that loads"),
    ("趁现在", "in the meantime"),
    ("与此同时", "in the meantime"),
    ("然后再", "and then"),
    ("接着再", "and then"),
    ("然后", "and then"),
    ("接着", "then"),
    ("不等等", "no wait"),
    ("不等一下", "no wait"),
    ("先等一下", "wait"),
    ("等一下", "wait"),
    ("等等", "wait"),
    ("其实", "actually"),
    ("不对", "actually"),
    ("算了", "scratch that"),
    ("不用了", "scratch that"),
    ("取消这个", "scratch that"),
    ("我的意思是", "i mean"),
    ("我是说", "i mean"),
    ("把它改成", "make it"),
    ("改成", "make it"),
    ("换成", "change the"),
    ("改为", "make it"),
    ("不要", "don't do"),
    ("别", "don't do"),
    ("顺便", "also"),
    ("同时", "also"),
    ("并且", "and"),
    ("还有", "also"),
    ("但是", "but"),
    ("不过", "but"),
];

const FILLERS: &[&str] = &["嗯", "呃", "诶", "哎", "那个", "就是", "然后", "麻烦", "请", "帮我", "请问"];
const BARE_VERBS: &[&str] = &[
    "打开", "启动", "关闭", "关掉", "点击", "点", "输入", "搜索", "查", "查找", "画", "创建",
    "新建", "添加", "发送", "发", "删除", "删掉", "复制", "粘贴", "切换", "滚动", "滑动", "改成",
];

fn is_han(c: char) -> bool {
    matches!(c, '\u{4E00}'..='\u{9FFF}')
}

fn is_kana(c: char) -> bool {
    matches!(c, '\u{3040}'..='\u{30FF}')
}

/// True when the string contains Han characters and no Japanese kana.
pub fn has_chinese(s: &str) -> bool {
    s.chars().any(is_han) && !s.chars().any(is_kana)
}

/// Normalizes Chinese and mixed Chinese/English text for deterministic matching:
/// folds full-width ASCII, strips punctuation, collapses spaces between Han characters,
/// and preserves single spaces between ASCII words.
pub fn normalize(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut pending_space = false;
    let mut prev_is_ascii_alnum = false;
    for ch in s.chars() {
        let mapped = match ch {
            '\u{3000}' => ' ',
            '\u{FF01}'..='\u{FF5E}' => char::from_u32(ch as u32 - 0xFEE0).unwrap_or(ch),
            c if c.is_ascii_uppercase() => c.to_ascii_lowercase(),
            c => c,
        };
        if mapped.is_whitespace()
            || matches!(
                mapped,
                '.' | '!' | '?' | ',' | ';' | ':' | '。' | '！' | '？' | '，' | '、' | '；'
                    | '：' | '…' | '"' | '\'' | '“' | '”' | '‘' | '’' | '（' | '）' | '(' | ')'
            )
        {
            if !out.is_empty() {
                pending_space = true;
            }
            continue;
        }
        let cur_is_ascii_alnum = mapped.is_ascii_alphanumeric();
        if pending_space && prev_is_ascii_alnum && cur_is_ascii_alnum {
            out.push(' ');
        }
        out.push(mapped);
        prev_is_ascii_alnum = cur_is_ascii_alnum;
        pending_space = false;
    }
    out
}

fn strip_fillers(mut text: &str) -> &str {
    loop {
        let before = text;
        for f in LEADING_FILLERS {
            if let Some(rest) = text.strip_prefix(f) {
                if !rest.is_empty() {
                    text = rest;
                    break;
                }
            }
        }
        if text == before {
            break;
        }
    }
    loop {
        let before = text;
        for f in TRAILING_FILLERS {
            if let Some(rest) = text.strip_suffix(f) {
                if !rest.is_empty() {
                    text = rest;
                    break;
                }
            }
        }
        if text == before {
            break;
        }
    }
    text
}

fn lookup(table: &[(&'static str, &[&str])], text: &str) -> Option<&'static str> {
    table
        .iter()
        .find(|(_, forms)| forms.contains(&text))
        .map(|(english, _)| *english)
}

fn target(raw: &str) -> Option<String> {
    let text = raw.trim();
    let text = text.strip_prefix("我的").unwrap_or(text);
    let text = ["应用", "软件", "程序", "网站", "网页"]
        .iter()
        .find_map(|p| text.strip_prefix(p))
        .unwrap_or(text)
        .trim();
    if let Some(known) = lookup(TARGETS, text) {
        return Some(known.into());
    }
    // Allow direct ASCII app/site names like "打开 VS Code" or "打开 Chrome".
    (!text.is_empty()
        && text.is_ascii()
        && !text.contains([':', '/'])
        && text.split_whitespace().count() <= 3)
        .then(|| text.to_owned())
}

/// "在YouTube搜索 Rust 教程" / "打开谷歌搜索天气" -> "search youtube for Rust 教程".
fn search(raw: &str) -> Option<String> {
    let trimmed = raw
        .trim()
        .trim_end_matches(['.', '!', '?', '。', '！', '？', '…', ' ']);
    if trimmed.contains(['\n', '"', '«', '“']) || trimmed.chars().count() > 120 {
        return None;
    }
    let clean = strip_fillers(trimmed);
    let patterns: &[(&str, &str)] = &[
        ("在youtube上搜索", "search youtube for "),
        ("在youtube搜索", "search youtube for "),
        ("在油管上搜索", "search youtube for "),
        ("在油管搜索", "search youtube for "),
        ("打开youtube并搜索", "search youtube for "),
        ("打开youtube搜索", "search youtube for "),
        ("打开油管并搜索", "search youtube for "),
        ("打开油管搜索", "search youtube for "),
        ("在google上搜索", "search google for "),
        ("在google搜索", "search google for "),
        ("在谷歌上搜索", "search google for "),
        ("在谷歌搜索", "search google for "),
        ("打开google并搜索", "search google for "),
        ("打开google搜索", "search google for "),
        ("打开谷歌并搜索", "search google for "),
        ("打开谷歌搜索", "search google for "),
    ];
    let lower = clean.to_lowercase();
    for &(prefix, english) in patterns {
        if lower.starts_with(prefix) {
            let prefix_chars = prefix.chars().count();
            let q: String = clean.chars().skip(prefix_chars).collect();
            let q = q.trim().trim_start_matches([':', '：', ' ']);
            let q = q.strip_prefix("一下").unwrap_or(q).trim();
            let q = q.trim_end_matches(['吧', '啊', '呢', ' ']);
            if !q.is_empty() && q.chars().count() <= 60 {
                return Some(format!("{english}{q}"));
            }
        }
    }
    None
}

/// The English command for a complete Chinese one: "帮我打开计算器。" -> "open calculator".
/// `None` when the text is not Chinese or not a known command.
pub fn command(raw: &str) -> Option<String> {
    if !has_chinese(raw) || raw.contains("://") {
        return None;
    }
    // Only accept intact Traditional Chinese commands here. Normalization below
    // removes question marks and quotation marks needed to distinguish asides.
    let line = raw.trim();
    let body = line.strip_suffix(['。', '！', '.', '!']).unwrap_or(line);
    match body.to_ascii_lowercase().as_str() {
        "打開計算機" | "開啟計算機" | "打開計算器" | "開啟計算器" => return Some("open calculator".into()),
        "打開github" | "開啟github" => return Some("open github".into()),
        _ => {}
    }
    if let Some(s) = search(raw) {
        return Some(s);
    }
    let clean = normalize(raw);
    if let Some(english) = lookup(PHRASES, &clean) {
        return Some(english.into());
    }
    let text = strip_fillers(&clean);
    if let Some(english) = lookup(PHRASES, text) {
        return Some(english.into());
    }
    if let Some(rest) = RETURN_VERBS.iter().find_map(|v| text.strip_prefix(v)) {
        return target(rest).map(|t| format!("go back to {t}"));
    }
    let rest = OPEN_VERBS.iter().find_map(|v| text.strip_prefix(v))?;
    target(rest).map(|t| format!("open {t}"))
}

/// Translate only the opening of a longer Chinese sentence: "改成红色" -> "make it 红色".
pub fn lead(raw: &str) -> Option<String> {
    if !has_chinese(raw) {
        return None;
    }
    let trimmed = raw
        .trim()
        .trim_end_matches(['.', '!', '?', '。', '！', '？', '…', ' ']);
    let text = strip_fillers(trimmed);
    let (rest, english) = LEADS
        .iter()
        .find_map(|(zh, en)| text.strip_prefix(zh).map(|rest| (rest, *en)))?;
    let rest = rest.trim_start_matches([' ', ',', '，', '、']);
    if rest.is_empty() {
        return None;
    }
    if matches!(english, "and" | "also" | "and then") {
        if let Some(tail) = OPEN_VERBS.iter().find_map(|v| rest.strip_prefix(v)) {
            if !tail.trim().is_empty() {
                return Some(format!("{english} open {}", tail.trim()));
            }
        }
    }
    Some(format!("{english} {rest}"))
}

/// The command, or failing that the sentence with a translated opening.
pub fn interpret(raw: &str) -> Option<String> {
    command(raw).or_else(|| lead(raw))
}

/// Whether the whole text stops, pauses, or drops the current task.
pub fn is_control(raw: &str) -> bool {
    command(raw).is_some_and(|c| {
        matches!(
            c.as_str(),
            "stop"
                | "cancel"
                | "stop everything"
                | "wait"
                | "scratch that"
                | "never mind"
                | "cancel previous task"
                | "cancel first task"
        )
    })
}

/// Standalone courtesy phrases that must not interrupt or extend a running task.
pub fn is_thanks(raw: &str) -> bool {
    if !has_chinese(raw) {
        return false;
    }
    let clean = normalize(raw);
    matches!(
        clean.as_str(),
        "谢谢" | "谢谢你" | "多谢" | "感谢" | "非常感谢" | "太好了" | "很好" | "很棒" | "真棒"
            | "干得好" | "做得好" | "完美" | "不错" | "辛苦了"
    )
}

/// A task that deletes or uninstalls something must not be resumed automatically.
pub fn is_destructive(goal: &str) -> bool {
    if !has_chinese(goal) {
        return false;
    }
    ["删除", "删掉", "永久删除", "彻底删除", "卸载", "清空回收站", "清空废纸篓", "清空所有"]
        .iter()
        .any(|kw| goal.contains(kw))
}

/// Words that carry no request of their own.
pub fn is_filler(word: &str) -> bool {
    has_chinese(word) && FILLERS.contains(&normalize(word).as_str())
}

/// Verbs that need an object before there is anything to do.
pub fn is_bare_verb(word: &str) -> bool {
    has_chinese(word) && BARE_VERBS.contains(&normalize(word).as_str())
}

/// The speaker paused before naming the object ("打开", "帮我打开", "搜索").
pub fn is_unfinished(text: &str) -> bool {
    if !has_chinese(text) || command(text).is_some() {
        return false;
    }
    let clean = normalize(text);
    let stripped = strip_fillers(&clean);
    BARE_VERBS.contains(&stripped) || ["打开", "帮我打开", "搜索", "查找", "点", "点击", "画一个", "打开我的"]
        .iter()
        .any(|tail| clean.ends_with(tail))
}

/// "打开设置" may continue with "...里的隐私". Wait for the end of the phrase.
pub fn may_continue(raw: &str) -> bool {
    has_chinese(raw)
        && command(raw).is_some_and(|c| {
            ["settings", "documents", "downloads", "desktop"]
                .iter()
                .any(|t| c.ends_with(t))
        })
}

const APP_CMD_PHRASES: &[(&str, AppCommand)] = &[
    ("停止监听", AppCommand::StopListening),
    ("别听了", AppCommand::StopListening),
    ("不用听了", AppCommand::StopListening),
    ("关闭麦克风", AppCommand::StopListening),
    ("关掉麦克风", AppCommand::StopListening),
    ("静音麦克风", AppCommand::StopListening),
    ("关闭语音", AppCommand::StopListening),
    ("隐藏灵动岛", AppCommand::HideNotch),
    ("收起灵动岛", AppCommand::HideNotch),
    ("关闭灵动岛", AppCommand::HideNotch),
    ("隐藏顶部栏", AppCommand::HideNotch),
    ("显示灵动岛", AppCommand::ShowNotch),
    ("打开灵动岛", AppCommand::ShowNotch),
    ("展开灵动岛", AppCommand::ShowNotch),
    ("打开buadive", AppCommand::OpenWindow),
    ("显示buadive", AppCommand::OpenWindow),
    ("打开主窗口", AppCommand::OpenWindow),
    ("隐藏回复", AppCommand::HideOutput),
    ("收起回复", AppCommand::HideOutput),
    ("看完了", AppCommand::HideOutput),
    ("停止朗读", AppCommand::StopSpeaking),
    ("别说话了", AppCommand::StopSpeaking),
    ("安静", AppCommand::StopSpeaking),
];

const APP_JOINERS: &[&str] = &["并且", "然后", "接着", "并", "和", "再"];

/// Parses standalone Chinese app-control utterances ("停止监听并隐藏灵动岛").
pub fn app_commands(raw: &str) -> Option<Vec<AppCommand>> {
    if !has_chinese(raw) {
        return None;
    }
    // Never treat negated forms like "不要隐藏灵动岛" as an app command.
    let clean = normalize(raw);
    if clean.starts_with("不要") || clean.starts_with("别隐藏") || clean.starts_with("别关闭") || clean.starts_with("怎么") || clean.starts_with("如何") {
        return None;
    }
    let mut rest = strip_fillers(&clean);
    let mut out = Vec::new();
    let mut dangling = false;
    while !rest.is_empty() {
        if let Some((phrase, cmd)) = APP_CMD_PHRASES
            .iter()
            .filter(|(p, _)| rest.starts_with(p))
            .max_by_key(|(p, _)| p.len())
        {
            out.push(*cmd);
            rest = &rest[phrase.len()..];
            dangling = false;
            continue;
        }
        if let Some(join) = APP_JOINERS.iter().find(|j| rest.starts_with(**j)) {
            if out.is_empty() {
                return None;
            }
            rest = &rest[join.len()..];
            dangling = true;
            continue;
        }
        if let Some(f) = LEADING_FILLERS.iter().chain(TRAILING_FILLERS.iter()).find(|f| rest.starts_with(**f)) {
            rest = &rest[f.len()..];
            continue;
        }
        return None;
    }
    (!out.is_empty() && !dangling).then_some(out)
}

/// Whether an unfinished Chinese utterance could still resolve to app commands alone.
pub fn may_become_app_command(raw: &str) -> bool {
    if !has_chinese(raw) {
        return false;
    }
    if app_commands(raw).is_some() {
        return true;
    }
    let clean = normalize(raw);
    if clean.is_empty() || clean.starts_with("不要") || clean.starts_with("怎么") {
        return false;
    }
    let mut rest = strip_fillers(&clean);
    while let Some((phrase, _)) = APP_CMD_PHRASES
        .iter()
        .filter(|(p, _)| rest.starts_with(p))
        .max_by_key(|(p, _)| p.len())
    {
        rest = &rest[phrase.len()..];
        if let Some(join) = APP_JOINERS.iter().find(|j| rest.starts_with(**j)) {
            rest = &rest[join.len()..];
        }
    }
    !rest.is_empty() && APP_CMD_PHRASES.iter().any(|(p, _)| p.starts_with(rest))
}

const REFUSALS: &[&str] = &[
    "不要", "别发", "别点", "别删", "别买", "别付", "取消", "拒绝", "算了", "停止", "停下",
    "不行", "不可以", "不同意", "不允许", "不确认", "不发", "不买", "不删", "不是",
];
const APPROVALS: &[&str] = &[
    "允许", "同意", "确认", "可以", "好的", "好", "行", "继续", "发吧", "点吧", "执行", "没问题",
    "批准", "通过", "是的", "对",
];
const QUESTION_MARKERS: &[&str] = &["吗", "呢", "么", "什么", "为什么", "怎么", "好不好", "行不行", "要不要", "能不能"];

/// The spoken answer to a confirmation card. Refusal always wins; approvals must stand alone
/// and never carry question words ("可以吗？", "这是什么？").
pub fn answer(raw: &str) -> Option<bool> {
    if !has_chinese(raw) {
        return None;
    }
    if raw.contains(['?', '？']) || QUESTION_MARKERS.iter().any(|q| raw.contains(q)) {
        return None;
    }
    let clean = normalize(raw);
    if clean == "不" || REFUSALS.iter().any(|r| clean.contains(r)) {
        return Some(false);
    }
    let text = strip_fillers(&clean);
    if APPROVALS.contains(&clean.as_str()) || APPROVALS.contains(&text) {
        return Some(true);
    }
    // Allow short combinations like "好的允许" or "可以继续".
    let mut rem = clean.as_str();
    let mut matched = false;
    while !rem.is_empty() {
        if let Some(a) = APPROVALS
            .iter()
            .filter(|a| rem.starts_with(**a))
            .max_by_key(|a| a.len())
        {
            rem = &rem[a.len()..];
            matched = true;
        } else if let Some(f) = TRAILING_FILLERS.iter().find(|f| rem.starts_with(**f)) {
            rem = &rem[f.len()..];
        } else {
            return None;
        }
    }
    matched.then_some(true)
}

/// Whole Chinese UI labels that transmit, publish, purchase, transfer money, or delete.
const CONSEQUENTIAL_LABELS: &[&str] = &[
    "发送", "发布", "发表", "发帖", "转发", "评论", "回复", "提交", "投稿",
    "支付", "付款", "立即支付", "确认支付", "去支付", "去付款", "购买", "立即购买", "下单",
    "提交订单", "确认订单", "结算", "去结算", "转账", "确认转账", "提现", "充值",
    "删除", "删掉", "永久删除", "彻底删除", "确认删除", "移除", "清空", "卸载",
    "注销", "注销账号", "退出登录", "确认发送", "确认发布", "确认提交",
];

const CONSEQUENTIAL_PREFIXES: &[&str] = &[
    "发送", "发布", "发表", "支付", "付款", "立即支付", "确认支付", "购买", "立即购买",
    "提交订单", "转账", "提现", "删除", "永久删除", "彻底删除", "确认删除", "清空回收站",
    "清空废纸篓", "卸载", "注销账号",
];

/// Layer-ordering actions in drawing apps where nothing leaves the computer.
const HARMLESS_LABELS: &[&str] = &["置于底层", "下移一层", "后移一层", "移至底层"];

/// Whether a Chinese UI control label sends, publishes, buys, transfers money, or deletes.
pub fn is_consequential_label(label: &str) -> bool {
    if !has_chinese(label) {
        return false;
    }
    let clean = normalize(label);
    let clean = clean.trim_matches(|c: char| !c.is_alphanumeric());
    if HARMLESS_LABELS.iter().any(|h| clean.starts_with(h)) {
        return false;
    }
    CONSEQUENTIAL_LABELS.contains(&clean)
        || CONSEQUENTIAL_PREFIXES.iter().any(|p| clean.starts_with(p))
}

/// Whether a Chinese input box sends a message or comment on Enter.
pub fn is_message_field(label: &str) -> bool {
    if !has_chinese(label) || is_search_field(label) {
        return false;
    }
    let clean = normalize(label);
    ["发送消息", "输入消息", "写评论", "添加评论", "发表评论", "发布你的回复", "回复", "私信", "说点什么", "发帖"]
        .iter()
        .any(|w| clean.contains(w))
}

/// Whether a Chinese input box is a search bar rather than a message composer.
pub fn is_search_field(label: &str) -> bool {
    if !has_chinese(label) {
        return false;
    }
    let clean = normalize(label);
    ["搜索", "查找", "检索"].iter().any(|w| clean.contains(w))
}

/// Sensitive Chinese terms that must never be altered by contextual speech correction.
pub fn has_credential_marker(text: &str) -> bool {
    has_chinese(text)
        && ["密码", "口令", "验证码", "动态码", "密钥", "银行卡号", "身份证号"]
            .iter()
            .any(|kw| text.contains(kw))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn complete_commands_map_to_known_english_ones() {
        for (zh, en) in [
            ("停止。", "stop"),
            ("停下来！", "stop"),
            ("取消", "cancel"),
            ("全部停止", "stop everything"),
            ("等一下", "wait"),
            ("算了", "scratch that"),
            ("帮我打开计算器。", "open calculator"),
            ("打開計算機。", "open calculator"),
            ("開啟GitHub！", "open github"),
            ("请打开 YouTube", "open youtube"),
            ("打开 VS Code", "open vs code"),
            ("打开下载文件夹", "open downloads"),
            ("回到 YouTube", "go back to youtube"),
            ("往下滑。", "scroll down"),
            ("稍微往下滑", "scroll down a bit"),
            ("往上滑一点", "scroll up a bit"),
            ("回到顶部", "scroll to the top"),
            ("关闭标签页", "close tab"),
            ("调大音量", "volume up"),
            ("撤销上一步", "undo"),
            ("在YouTube搜索 Rust 教程", "search youtube for Rust 教程"),
            ("打开谷歌搜索明天天气", "search google for 明天天气"),
        ] {
            assert_eq!(command(zh).as_deref(), Some(en), "{zh}");
        }
    }

    #[test]
    fn everything_else_and_other_languages_are_left_alone() {
        for text in [
            "",
            "stop",
            "open calculator",
            "携帯にはそうそうあるある",
            "不要停止",
            "開啟GitHub？", "開啟GitHub?", "“打開計算機”", "「打開計算機」", "打開，計算機。",
            "画一个红屋顶的房子",
            "打开浏览器的隐私设置",
            "打开 https://example.com/path",
            "关闭这个弹窗",
        ] {
            assert_eq!(command(text), None, "{text}");
        }
    }

    #[test]
    fn openings_keep_the_rest_of_the_sentence() {
        for (zh, en) in [
            ("改成红色", "make it 红色"),
            ("然后打开记事本", "and then open 记事本"),
            ("算了，打开画图", "scratch that 打开画图"),
            ("等一下，不是这个", "wait 不是这个"),
            ("不要关掉窗口", "don't do 关掉窗口"),
        ] {
            assert_eq!(lead(zh).as_deref(), Some(en), "{zh}");
        }
        assert_eq!(lead("make it red"), None);
    }

    #[test]
    fn a_refusal_wins_and_an_approval_must_stand_alone() {
        for text in ["不要", "取消", "拒绝", "好的，别发", "不行", "算了", "不"] {
            assert_eq!(answer(text), Some(false), "{text}");
        }
        for text in ["允许", "好的", "可以", "同意", "好的，允许", "确认"] {
            assert_eq!(answer(text), Some(true), "{text}");
        }
        for text in ["", "可以吗？", "好不好", "这是什么", "Yes", "No", "打开计算器"] {
            assert_eq!(answer(text), None, "{text}");
        }
    }

    #[test]
    fn labels_that_send_pay_or_delete_need_approval() {
        for label in [
            "发送", "发送消息", "发布", "评论", "立即支付", "支付 ¥99", "购买", "提交订单",
            "转账", "删除", "🗑 删除文件", "永久删除", "注销账号",
        ] {
            assert!(is_consequential_label(label), "{label}");
        }
        for safe in ["保存", "取消", "搜索", "置于底层", "下移一层", "Send", "打开"] {
            assert!(!is_consequential_label(safe), "{safe}");
        }
    }

    #[test]
    fn message_boxes_are_told_from_search_boxes() {
        assert!(is_message_field("输入消息"));
        assert!(is_message_field("写评论"));
        assert!(is_message_field("发布你的回复"));
        assert!(!is_message_field("搜索消息"));
        assert!(!is_message_field("搜索"));
        assert!(is_search_field("搜索推特"));
    }

    #[test]
    fn app_commands_and_unfinished_prefixes_match_cleanly() {
        assert_eq!(app_commands("停止监听"), Some(vec![AppCommand::StopListening]));
        assert_eq!(
            app_commands("请停止监听并隐藏灵动岛"),
            Some(vec![AppCommand::StopListening, AppCommand::HideNotch])
        );
        assert_eq!(app_commands("显示灵动岛"), Some(vec![AppCommand::ShowNotch]));
        assert_eq!(app_commands("不要隐藏灵动岛"), None);
        assert_eq!(app_commands("隐藏灵动岛并打开YouTube"), None);
        assert!(may_become_app_command("隐藏灵"));
        assert!(!may_become_app_command("打开计算器"));
    }

    #[test]
    fn courtesy_destructive_and_incomplete_checks_work() {
        assert!(is_thanks("谢谢你！") && is_thanks("太好了") && !is_thanks("发一条说谢谢的消息"));
        assert!(is_destructive("删除这个文件") && !is_destructive("打开下载文件夹"));
        assert!(is_unfinished("打开") && is_unfinished("帮我打开") && !is_unfinished("打开计算器"));
        assert!(may_continue("打开设置") && !may_continue("打开计算器"));
    }

    #[test]
    fn matching_is_far_below_one_audio_frame() {
        let text = "请帮我画一个带有红色屋顶和两扇窗户的大房子";
        let start = std::time::Instant::now();
        for _ in 0..1_000 {
            assert!(interpret(std::hint::black_box(text)).is_none());
        }
        let each = start.elapsed() / 1_000;
        assert!(each < std::time::Duration::from_millis(1), "{each:?}");
    }
}
