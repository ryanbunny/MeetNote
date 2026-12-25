use std::collections::{HashMap, HashSet};

use crate::detector::TencentMeetingState;
use crate::protocol::{
    AudioInputDeviceInfo, DisplayInfo, EnvironmentSnapshot, PermissionStatus, WindowInfo,
};

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RectF {
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
}

impl RectF {
    pub fn new(x: f64, y: f64, width: f64, height: f64) -> Self {
        Self {
            x,
            y,
            width: width.max(0.0),
            height: height.max(0.0),
        }
    }

    pub fn area(&self) -> f64 {
        self.width.max(0.0) * self.height.max(0.0)
    }

    pub fn mid_x(&self) -> f64 {
        self.x + self.width * 0.5
    }

    pub fn mid_y(&self) -> f64 {
        self.y + self.height * 0.5
    }

    pub fn min_x(&self) -> f64 {
        self.x
    }

    pub fn min_y(&self) -> f64 {
        self.y
    }

    pub fn max_x(&self) -> f64 {
        self.x + self.width
    }

    pub fn max_y(&self) -> f64 {
        self.y + self.height
    }

    pub fn contains_point(&self, px: f64, py: f64) -> bool {
        px >= self.x && px <= (self.x + self.width) && py >= self.y && py <= (self.y + self.height)
    }

    pub fn intersection(&self, other: &RectF) -> Option<RectF> {
        let x0 = self.x.max(other.x);
        let y0 = self.y.max(other.y);
        let x1 = (self.x + self.width).min(other.x + other.width);
        let y1 = (self.y + self.height).min(other.y + other.height);
        if x1 > x0 && y1 > y0 {
            Some(RectF::new(x0, y0, x1 - x0, y1 - y0))
        } else {
            None
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct MeetingWindowCandidate {
    pub window_id: u32,
    pub owner_pid: u32,
    pub window_layer: i32,
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
    pub title: String,
    pub app_name: String,
    pub exe_name: String,
    pub is_on_screen: bool,
}

impl MeetingWindowCandidate {
    pub fn frame(&self) -> RectF {
        RectF::new(self.x, self.y, self.width, self.height)
    }

    pub fn area(&self) -> f64 {
        self.width.max(0.0) * self.height.max(0.0)
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct DisplayCandidate {
    pub display_id: u32,
    pub frame: RectF,
    pub is_main: bool,
}

impl DisplayCandidate {
    pub fn area(&self) -> f64 {
        self.frame.area()
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SelfScreenShareTarget {
    MeetingWindow(u32),
    SharedAppWindow(u32, String),
    SharedDisplay(u32),
}

pub fn matches_tencent_process(exe_name: Option<&str>, title_or_app: Option<&str>) -> bool {
    if let Some(exe) = exe_name {
        let lower = exe.trim().to_ascii_lowercase();
        if !lower.is_empty()
            && (lower == "wemeetapp.exe"
                || lower == "wemeet.exe"
                || lower == "tencentmeeting.exe"
                || lower == "voovmeeting.exe"
                || lower.contains("wemeet")
                || lower.contains("tencentmeeting")
                || lower.contains("voovmeeting"))
        {
            return true;
        }
    }
    if let Some(name) = title_or_app {
        let lower = name.trim().to_lowercase();
        if !lower.is_empty()
            && (lower.contains("tencentmeeting")
                || lower.contains("腾讯会议")
                || lower.contains("voov")
                || lower.contains("wemeet"))
        {
            return true;
        }
    }
    false
}

pub fn is_screen_share_title(raw_title: &str) -> bool {
    let lower = raw_title.trim().to_lowercase();
    if lower.is_empty() {
        return false;
    }
    lower.contains("共享")
        || lower.contains("正在查看")
        || lower.contains("screen share")
        || lower.contains("sharing")
}

/// Matches titles that specifically belong to a local self-screen-share floating toolbar
/// or green border overlay. Excludes remote-viewer titles ("正在查看...") and speaker pills ("正在讲话: ...").
pub fn is_self_share_overlay_title(raw_title: &str) -> bool {
    let lower = raw_title.trim().to_lowercase();
    if lower.is_empty() {
        return false;
    }
    if lower.contains("正在查看")
        || lower.contains("viewing")
        || lower.contains("正在讲话")
        || lower.contains("发言")
        || lower.contains("speaking")
    {
        return false;
    }
    const KEYWORDS: &[&str] = &[
        "正在共享",
        "停止共享",
        "结束共享",
        "暂停共享",
        "共享屏幕",
        "屏幕共享",
        "共享控制",
        "新共享",
        "screen sharing",
        "sharing screen",
        "you are sharing",
        "stop share",
        "stop sharing",
        "pause share",
    ];
    KEYWORDS.iter().any(|kw| lower.contains(kw))
}

pub fn rect_iou(a: RectF, b: RectF) -> f64 {
    if a.width <= 0.0 || a.height <= 0.0 || b.width <= 0.0 || b.height <= 0.0 {
        return 0.0;
    }
    let Some(inter) = a.intersection(&b) else {
        return 0.0;
    };
    let inter_area = inter.area();
    let union_area = a.area() + b.area() - inter_area;
    if union_area <= 0.0 {
        return 0.0;
    }
    inter_area / union_area
}

pub fn is_explicit_login_title(raw_title: &str) -> bool {
    let lower = raw_title.trim().to_lowercase();
    if lower.is_empty() {
        return false;
    }
    const KEYWORDS: &[&str] = &["登录", "登入", "账号", "login", "log in", "sign in", "扫码"];
    KEYWORDS.iter().any(|kw| lower.contains(kw))
}

pub fn is_non_room_auxiliary_title(raw_title: &str) -> bool {
    let lower = raw_title.trim().to_lowercase();
    if lower.is_empty() || is_screen_share_title(&lower) {
        return false;
    }
    if is_explicit_login_title(&lower) {
        return true;
    }
    const AUX_EXACT: &[&str] = &[
        "全部会议",
        "历史会议",
        "预定会议",
        "预约会议",
        "加入会议",
        "快速会议",
        "特邀会议",
        "周期性会议",
        "通讯录",
        "联系人",
        "回顾",
        "录制",
        "云录制",
        "录音笔",
        "会议纪要",
        "妙记",
        "设置",
        "偏好设置",
        "个人中心",
        "消息",
        "通知",
        "关于",
        "检查更新",
        "帮助",
        "反馈",
        "主窗口",
        "主页",
        "首页",
        "大厅",
        "腾讯会议窗口",
        "main",
        "home",
        "lobby",
        "settings",
        "preferences",
        "all meetings",
        "history",
        "schedule",
        "join meeting",
        "contacts",
        "recordings",
        "about",
    ];
    AUX_EXACT.contains(&lower.as_str())
}

pub fn is_chinese_home_lobby_title(raw_title: &str) -> bool {
    raw_title.trim().to_lowercase() == "腾讯会议"
}

pub fn is_dedicated_room_default_title(raw_title: &str) -> bool {
    let lower = raw_title.trim().to_lowercase();
    matches!(
        lower.as_str(),
        "tencentmeeting" | "tencent meeting" | "wemeet" | "voov meeting"
    )
}

pub fn is_dedicated_chinese_room_window(
    candidate: &MeetingWindowCandidate,
    pool: &[&MeetingWindowCandidate],
) -> bool {
    if !is_dedicated_room_default_title(&candidate.title) {
        return false;
    }
    if candidate.app_name.trim() == "腾讯会议" {
        return true;
    }
    pool.iter()
        .any(|o| o.window_id != candidate.window_id && is_chinese_home_lobby_title(&o.title))
}

pub fn is_generic_lobby_title(raw_title: &str) -> bool {
    let lower = raw_title.trim().to_lowercase();
    if lower.is_empty() {
        return true;
    }
    const GENERIC_EXACT: &[&str] = &[
        "腾讯会议",
        "tencentmeeting",
        "tencent meeting",
        "wemeet",
        "wemeetapp",
        "voov",
        "voov meeting",
    ];
    GENERIC_EXACT.contains(&lower.as_str()) || is_non_room_auxiliary_title(&lower)
}

pub fn contains_nine_digit_meeting_id(raw_title: &str) -> bool {
    let mut consecutive = 0usize;
    for ch in raw_title.chars() {
        if ch.is_whitespace() || ch == '-' || ch == '_' {
            continue;
        }
        if ch.is_ascii_digit() {
            consecutive += 1;
            if consecutive >= 9 {
                return true;
            }
        } else {
            consecutive = 0;
        }
    }
    false
}

pub fn has_meeting_topic_or_id(raw_title: &str) -> bool {
    let trimmed = raw_title.trim();
    if trimmed.chars().count() < 2 {
        return false;
    }
    if contains_nine_digit_meeting_id(trimmed) {
        return true;
    }
    if is_non_room_auxiliary_title(trimmed) {
        return false;
    }
    !is_generic_lobby_title(trimmed)
}

pub fn score_meeting_room_candidate(
    candidate: &MeetingWindowCandidate,
    pool: &[&MeetingWindowCandidate],
) -> f64 {
    let mut score = candidate.area().max(1.0);
    if candidate.width >= candidate.height {
        score *= 1.25;
        let aspect = candidate.width / candidate.height.max(1.0);
        if (1.55..=1.92).contains(&aspect) {
            score *= 1.15;
        }
    } else {
        score *= 0.5;
    }

    if is_screen_share_title(&candidate.title) {
        score *= 6.0;
    } else if has_meeting_topic_or_id(&candidate.title) {
        score *= 3.0;
    } else if is_dedicated_chinese_room_window(candidate, pool) {
        score *= 3.2;
    } else if is_chinese_home_lobby_title(&candidate.title) {
        let has_other_landscape_room = pool.iter().any(|o| {
            o.window_id != candidate.window_id
                && o.width >= o.height
                && !is_non_room_auxiliary_title(&o.title)
                && !o.title.trim().is_empty()
        });
        if has_other_landscape_room {
            score *= 0.18;
        }
    } else if is_non_room_auxiliary_title(&candidate.title) {
        score *= 0.10;
    }

    if candidate.is_on_screen {
        score *= 1.12;
    }
    score
}

pub fn select_best_meeting_room_candidate<'a>(
    candidates: &'a [MeetingWindowCandidate],
    pid_set: &HashSet<u32>,
    excluding_window_ids: &HashSet<u32>,
) -> Option<&'a MeetingWindowCandidate> {
    if pid_set.is_empty() {
        return None;
    }
    let eligible: Vec<&MeetingWindowCandidate> = candidates
        .iter()
        .filter(|c| {
            pid_set.contains(&c.owner_pid)
                && c.window_layer == 0
                && c.width >= 420.0
                && c.height >= 280.0
                && !excluding_window_ids.contains(&c.window_id)
        })
        .collect();
    if eligible.is_empty() {
        return None;
    }

    let pool: Vec<&MeetingWindowCandidate> = if eligible.len() >= 2 {
        let max_area = eligible.iter().map(|c| c.area()).fold(0.0_f64, f64::max);
        let has_other_landscape_room = eligible.iter().any(|c| {
            !is_chinese_home_lobby_title(&c.title)
                && !is_non_room_auxiliary_title(&c.title)
                && c.width >= c.height
                && (is_screen_share_title(&c.title)
                    || has_meeting_topic_or_id(&c.title)
                    || is_dedicated_room_default_title(&c.title)
                    || (c.width >= 640.0 && c.height >= 360.0))
        });
        let non_lobby: Vec<&MeetingWindowCandidate> = eligible
            .iter()
            .copied()
            .filter(|c| {
                if is_screen_share_title(&c.title) {
                    return true;
                }
                if is_non_room_auxiliary_title(&c.title) {
                    return false;
                }
                if c.width < c.height {
                    return false;
                }
                if is_chinese_home_lobby_title(&c.title) && has_other_landscape_room {
                    return false;
                }
                if c.title.trim().is_empty() && c.width < 720.0 && c.area() < max_area * 0.45 {
                    return false;
                }
                true
            })
            .collect();
        if non_lobby.is_empty() {
            eligible
        } else {
            non_lobby
        }
    } else {
        eligible
    };

    pool.iter().copied().max_by(|lhs, rhs| {
        let ls = score_meeting_room_candidate(lhs, &pool);
        let rs = score_meeting_room_candidate(rhs, &pool);
        ls.total_cmp(&rs)
            .then_with(|| lhs.area().total_cmp(&rhs.area()))
            .then_with(|| lhs.window_id.cmp(&rhs.window_id))
    })
}

pub fn identify_lobby_window_ids(
    candidates: &[MeetingWindowCandidate],
    pid_set: &HashSet<u32>,
) -> HashSet<u32> {
    let mut lobby_ids = HashSet::new();
    if pid_set.is_empty() {
        return lobby_ids;
    }
    let normal_windows: Vec<&MeetingWindowCandidate> = candidates
        .iter()
        .filter(|c| {
            pid_set.contains(&c.owner_pid)
                && c.window_layer == 0
                && c.width >= 200.0
                && c.height >= 200.0
        })
        .collect();
    if normal_windows.is_empty() {
        return lobby_ids;
    }

    for c in &normal_windows {
        if !is_screen_share_title(&c.title) && is_non_room_auxiliary_title(&c.title) {
            lobby_ids.insert(c.window_id);
        }
    }

    let eligible: Vec<&MeetingWindowCandidate> = normal_windows
        .iter()
        .copied()
        .filter(|c| c.width >= 420.0 && c.height >= 280.0)
        .collect();
    if eligible.len() >= 2 {
        let max_area = eligible.iter().map(|c| c.area()).fold(0.0_f64, f64::max);
        let has_other_landscape_room = eligible.iter().any(|c| {
            !is_chinese_home_lobby_title(&c.title)
                && !is_non_room_auxiliary_title(&c.title)
                && c.width >= c.height
                && (is_screen_share_title(&c.title)
                    || has_meeting_topic_or_id(&c.title)
                    || is_dedicated_room_default_title(&c.title)
                    || (c.width >= 640.0 && c.height >= 360.0))
        });

        let non_lobby: HashSet<u32> = eligible
            .iter()
            .filter(|c| {
                if is_screen_share_title(&c.title) {
                    return true;
                }
                if is_non_room_auxiliary_title(&c.title) {
                    return false;
                }
                if c.width < c.height {
                    return false;
                }
                if is_chinese_home_lobby_title(&c.title) && has_other_landscape_room {
                    return false;
                }
                if c.title.trim().is_empty() && c.width < 720.0 && c.area() < max_area * 0.45 {
                    return false;
                }
                true
            })
            .map(|c| c.window_id)
            .collect();

        if !non_lobby.is_empty() {
            for c in &eligible {
                if !non_lobby.contains(&c.window_id) {
                    lobby_ids.insert(c.window_id);
                }
            }
        }
    }

    let has_landscape_room = eligible
        .iter()
        .any(|c| c.width >= c.height && !lobby_ids.contains(&c.window_id));
    if has_landscape_room {
        for c in &normal_windows {
            if c.width < c.height && !is_screen_share_title(&c.title) {
                lobby_ids.insert(c.window_id);
            }
        }
    }

    lobby_ids
}

pub fn best_display_for_rect<'a>(
    rect: RectF,
    displays: &'a [DisplayCandidate],
) -> Option<&'a DisplayCandidate> {
    if displays.is_empty() {
        return None;
    }
    let cx = rect.mid_x();
    let cy = rect.mid_y();
    if let Some(d) = displays.iter().find(|d| d.frame.contains_point(cx, cy)) {
        return Some(d);
    }
    let overlapping = displays.iter().max_by(|lhs, rhs| {
        let a0 = lhs.frame.intersection(&rect).map_or(0.0, |r| r.area());
        let a1 = rhs.frame.intersection(&rect).map_or(0.0, |r| r.area());
        a0.total_cmp(&a1)
    });
    if let Some(best) = overlapping {
        if best.frame.intersection(&rect).is_some() {
            return Some(best);
        }
    }
    displays.iter().find(|d| d.is_main).or(displays.first())
}

fn is_explicit_self_share_overlay(w: &MeetingWindowCandidate) -> bool {
    w.window_layer > 0
        && w.is_on_screen
        && w.width >= 80.0
        && w.height >= 20.0
        && is_self_share_overlay_title(&w.title)
}

fn is_eligible_untitled_or_share_overlay(w: &MeetingWindowCandidate) -> bool {
    if w.window_layer <= 0 || !w.is_on_screen {
        return false;
    }
    let trimmed = w.title.trim();
    trimmed.is_empty() || is_self_share_overlay_title(trimmed)
}

fn is_untitled_share_control_dock(
    w: &MeetingWindowCandidate,
    displays: &[DisplayCandidate],
) -> bool {
    if w.window_layer <= 0 || !w.is_on_screen || !w.title.trim().is_empty() {
        return false;
    }
    let aspect = w.width / w.height.max(1.0);
    // Form 1: Expanded 10-button screen-share toolbar (valid anywhere on screen, even dragged to bottom)
    if w.width >= 460.0 && w.height >= 28.0 && w.height <= 96.0 && aspect >= 5.8 {
        return true;
    }
    // Form 2: Collapsed thin top-edge screen-share strip
    if w.width >= 240.0 && w.height >= 18.0 && w.height <= 38.0 && aspect >= 6.2 {
        let top_offset = if let Some(disp) = best_display_for_rect(w.frame(), displays) {
            w.y - disp.frame.min_y()
        } else {
            w.y
        };
        if (-8.0..=44.0).contains(&top_offset) {
            return true;
        }
    }
    false
}

fn find_matched_shared_app_window<'a>(
    tencent_windows: &[MeetingWindowCandidate],
    all_windows: &'a [MeetingWindowCandidate],
    displays: &[DisplayCandidate],
    tencent_pids: &HashSet<u32>,
    tencent_ids: &HashSet<u32>,
) -> Option<&'a MeetingWindowCandidate> {
    let border_overlays: Vec<&MeetingWindowCandidate> = tencent_windows
        .iter()
        .filter(|b| is_eligible_untitled_or_share_overlay(b) && b.width >= 380.0 && b.height >= 240.0)
        .collect();
    if border_overlays.is_empty() {
        return None;
    }

    let non_tencent_apps: Vec<&MeetingWindowCandidate> = all_windows
        .iter()
        .filter(|w| {
            !tencent_pids.contains(&w.owner_pid)
                && !tencent_ids.contains(&w.window_id)
                && w.window_layer == 0
                && w.is_on_screen
                && w.width >= 360.0
                && w.height >= 220.0
        })
        .collect();
    if non_tencent_apps.is_empty() {
        return None;
    }

    let mut best_match: Option<(f64, &'a MeetingWindowCandidate)> = None;
    for border in &border_overlays {
        let bf = border.frame();
        for app_win in &non_tencent_apps {
            let af = app_win.frame();
            let disp_area = best_display_for_rect(af, displays).map_or(0.0, DisplayCandidate::area);
            if disp_area > 0.0
                && (app_win.area() >= disp_area * 0.92 || border.area() >= disp_area * 0.92)
            {
                continue;
            }
            if (bf.min_x() - af.min_x()).abs() > 24.0
                || (bf.min_y() - af.min_y()).abs() > 24.0
                || (bf.max_x() - af.max_x()).abs() > 24.0
                || (bf.max_y() - af.max_y()).abs() > 24.0
            {
                continue;
            }
            let iou = rect_iou(bf, af);
            if iou < 0.84 {
                continue;
            }
            let replace = match best_match {
                None => true,
                Some((cur_iou, cur_win)) => {
                    iou > cur_iou
                        || ((iou - cur_iou).abs() < 1e-9 && app_win.area() > cur_win.area())
                }
            };
            if replace {
                best_match = Some((iou, app_win));
            }
        }
    }
    best_match.map(|(_, w)| w)
}

fn find_full_display_share_border<'a>(
    tencent_windows: &[MeetingWindowCandidate],
    displays: &'a [DisplayCandidate],
    on_screen_room: &[MeetingWindowCandidate],
) -> Option<&'a DisplayCandidate> {
    if displays.is_empty() {
        return None;
    }
    let mut best: Option<(f64, &'a DisplayCandidate)> = None;
    for b in tencent_windows
        .iter()
        .filter(|w| is_eligible_untitled_or_share_overlay(w))
    {
        let is_untitled = b.title.trim().is_empty();
        for disp in displays {
            let dw = disp.frame.width;
            let dh = disp.frame.height;
            if dw <= 0.0 || dh <= 0.0 {
                continue;
            }
            if b.width < dw * 0.90 || b.height < dh * 0.84 {
                continue;
            }
            let iou = rect_iou(b.frame(), disp.frame);
            if iou < 0.80 {
                continue;
            }
            // Guard against untitled watermark/annotation overlay atop Tencent's own full-screen room window
            if is_untitled
                && on_screen_room
                    .iter()
                    .any(|r| rect_iou(r.frame(), disp.frame) >= 0.75)
            {
                continue;
            }
            let replace = match best {
                None => true,
                Some((cur_iou, _)) => iou > cur_iou,
            };
            if replace {
                best = Some((iou, disp));
            }
        }
    }
    best.map(|(_, d)| d)
}

pub fn detect_self_screen_share_target(
    tencent_windows: &[MeetingWindowCandidate],
    all_windows: &[MeetingWindowCandidate],
    displays: &[DisplayCandidate],
    known_lobby_ids: &HashSet<u32>,
    previous_meeting_window_id: Option<u32>,
    tencent_in_call: bool,
) -> Option<SelfScreenShareTarget> {
    let _ = previous_meeting_window_id;
    let tencent_pids: HashSet<u32> = tencent_windows.iter().map(|w| w.owner_pid).collect();
    let tencent_ids: HashSet<u32> = tencent_windows.iter().map(|w| w.window_id).collect();
    let dynamic_lobby = identify_lobby_window_ids(tencent_windows, &tencent_pids);
    let excluded_lobby: HashSet<u32> = known_lobby_ids.union(&dynamic_lobby).copied().collect();

    let any_room: Vec<MeetingWindowCandidate> = tencent_windows
        .iter()
        .filter(|w| {
            w.window_layer == 0
                && w.width >= 420.0
                && w.height >= 280.0
                && !excluded_lobby.contains(&w.window_id)
        })
        .cloned()
        .collect();
    let on_screen_room: Vec<MeetingWindowCandidate> =
        any_room.iter().filter(|w| w.is_on_screen).cloned().collect();

    let explicit_overlays: Vec<&MeetingWindowCandidate> = tencent_windows
        .iter()
        .filter(|w| is_explicit_self_share_overlay(w))
        .collect();
    let share_control_docks: Vec<&MeetingWindowCandidate> = tencent_windows
        .iter()
        .filter(|w| is_untitled_share_control_dock(w, displays))
        .collect();
    let can_match_single_window_border =
        !explicit_overlays.is_empty() || !share_control_docks.is_empty() || any_room.is_empty();
    let fallback_main_display_id = displays
        .iter()
        .find(|d| d.is_main)
        .or(displays.first())
        .map(|d| d.display_id);

    // Rule B1: Green border overlay tightly hugging all 4 edges of a single non-Tencent app window
    if can_match_single_window_border {
        if let Some(matched) = find_matched_shared_app_window(
            tencent_windows,
            all_windows,
            displays,
            &tencent_pids,
            &tencent_ids,
        ) {
            let title = matched.title.trim();
            let app = matched.app_name.trim();
            let display_title = if !title.is_empty() {
                title.to_string()
            } else if !app.is_empty() {
                app.to_string()
            } else {
                "共享窗口".to_string()
            };
            return Some(SelfScreenShareTarget::SharedAppWindow(
                matched.window_id,
                display_title,
            ));
        }
    }

    // Rule B2: Full-display green share border overlay
    if let Some(shared_disp) =
        find_full_display_share_border(tencent_windows, displays, &on_screen_room)
    {
        return Some(SelfScreenShareTarget::SharedDisplay(shared_disp.display_id));
    }

    // Rule A: Explicit local self-share toolbar/overlay title
    if let Some(explicit) = explicit_overlays.first() {
        if let Some(disp_id) = best_display_for_rect(explicit.frame(), displays)
            .map(|d| d.display_id)
            .or(fallback_main_display_id)
        {
            return Some(SelfScreenShareTarget::SharedDisplay(disp_id));
        }
    }

    // Rule C: Main room vanished during active call AND an untitled ultra-wide share control dock is visible
    if any_room.is_empty() && tencent_in_call {
        if let Some(dock) = share_control_docks.first() {
            if let Some(disp_id) = best_display_for_rect(dock.frame(), displays)
                .map(|d| d.display_id)
                .or(fallback_main_display_id)
            {
                return Some(SelfScreenShareTarget::SharedDisplay(disp_id));
            }
        }
    }

    if let Some(best) =
        select_best_meeting_room_candidate(&on_screen_room, &tencent_pids, &excluded_lobby)
    {
        return Some(SelfScreenShareTarget::MeetingWindow(best.window_id));
    }
    if let Some(best) = select_best_meeting_room_candidate(&any_room, &tencent_pids, &excluded_lobby)
    {
        return Some(SelfScreenShareTarget::MeetingWindow(best.window_id));
    }
    None
}

const EXCLUDED_SHAREABLE_EXES: &[&str] = &[
    "meetnote.exe",
    "explorer.exe",
    "searchhost.exe",
    "searchapp.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "textinputhost.exe",
    "lockapp.exe",
    "applicationframehost.exe",
];

pub fn build_environment_snapshot(
    meeting_state: &TencentMeetingState,
    displays: &[DisplayCandidate],
    all_windows: &[MeetingWindowCandidate],
    audio_inputs: Vec<AudioInputDeviceInfo>,
    mic_permission: String,
    error: Option<String>,
) -> EnvironmentSnapshot {
    let display_infos: Vec<DisplayInfo> = displays
        .iter()
        .map(|d| DisplayInfo {
            display_id: d.display_id,
            width: d.frame.width.round() as i32,
            height: d.frame.height.round() as i32,
            is_main: d.is_main,
        })
        .collect();

    let mut tencent_pids: HashSet<u32> = meeting_state.pids.iter().copied().collect();
    for w in all_windows {
        if matches_tencent_process(Some(&w.exe_name), Some(&w.app_name)) {
            tencent_pids.insert(w.owner_pid);
        }
    }

    let empty_excl = HashSet::new();
    let best_room = select_best_meeting_room_candidate(all_windows, &tencent_pids, &empty_excl);
    let best_room_id = best_room.map(|w| w.window_id);

    let mut tencent_windows: Vec<WindowInfo> = all_windows
        .iter()
        .filter(|w| {
            tencent_pids.contains(&w.owner_pid)
                && w.window_layer == 0
                && w.width >= 160.0
                && w.height >= 120.0
        })
        .map(|w| {
            let raw_title = w.title.trim();
            let is_best = best_room_id == Some(w.window_id);
            let is_share = is_screen_share_title(raw_title);
            let display_title = if !raw_title.is_empty() {
                raw_title.to_string()
            } else if is_best {
                "腾讯会议室".to_string()
            } else {
                "腾讯会议窗口".to_string()
            };
            WindowInfo {
                window_id: w.window_id,
                title: display_title,
                app_name: if w.app_name.is_empty() {
                    "TencentMeeting".to_string()
                } else {
                    w.app_name.clone()
                },
                bundle_id: if w.exe_name.is_empty() {
                    "wemeetapp.exe".to_string()
                } else {
                    w.exe_name.clone()
                },
                width: w.width.round() as i32,
                height: w.height.round() as i32,
                is_on_screen: w.is_on_screen,
                is_tencent_meeting: true,
                is_meeting_room: is_best,
                is_screen_share: is_share,
            }
        })
        .collect();

    tencent_windows.sort_by(|lhs, rhs| {
        rhs.is_meeting_room
            .cmp(&lhs.is_meeting_room)
            .then_with(|| rhs.is_screen_share.cmp(&lhs.is_screen_share))
            .then_with(|| (rhs.width * rhs.height).cmp(&(lhs.width * lhs.height)))
    });

    let mut shareable_windows: Vec<WindowInfo> = all_windows
        .iter()
        .filter(|w| {
            if w.window_layer != 0 || !w.is_on_screen || w.width < 300.0 || w.height < 200.0 {
                return false;
            }
            let exe_lower = w.exe_name.trim().to_ascii_lowercase();
            if !exe_lower.is_empty() && EXCLUDED_SHAREABLE_EXES.contains(&exe_lower.as_str()) {
                return false;
            }
            let title = w.title.trim();
            let app = w.app_name.trim();
            !title.is_empty() || !app.is_empty()
        })
        .map(|w| {
            let raw_title = w.title.trim();
            let app = w.app_name.trim();
            let display_title = if !raw_title.is_empty() {
                raw_title.to_string()
            } else {
                app.to_string()
            };
            let is_tencent = tencent_pids.contains(&w.owner_pid);
            let is_best = best_room_id == Some(w.window_id);
            let is_share = is_tencent && is_screen_share_title(raw_title);
            WindowInfo {
                window_id: w.window_id,
                title: display_title.clone(),
                app_name: if app.is_empty() {
                    display_title
                } else {
                    app.to_string()
                },
                bundle_id: w.exe_name.clone(),
                width: w.width.round() as i32,
                height: w.height.round() as i32,
                is_on_screen: w.is_on_screen,
                is_tencent_meeting: is_tencent,
                is_meeting_room: is_best,
                is_screen_share: is_share,
            }
        })
        .collect();

    shareable_windows.sort_by(|lhs, rhs| {
        (rhs.width * rhs.height)
            .cmp(&(lhs.width * lhs.height))
            .then_with(|| lhs.window_id.cmp(&rhs.window_id))
    });
    shareable_windows.truncate(40);

    let active_window = best_room
        .map(|w| {
            let t = w.title.trim();
            if !t.is_empty() {
                t.to_string()
            } else {
                "腾讯会议".to_string()
            }
        })
        .or_else(|| tencent_windows.first().map(|w| w.title.clone()));

    let running = meeting_state.is_running || !tencent_pids.is_empty();
    let bundle_id = meeting_state.bundle_id.clone().or_else(|| {
        if running {
            Some("wemeetapp.exe".to_string())
        } else {
            None
        }
    });

    EnvironmentSnapshot {
        platform: "windows".to_string(),
        permissions: PermissionStatus {
            screen_recording: true,
            microphone: mic_permission,
        },
        tencent_meeting_running: running,
        tencent_meeting_in_call: meeting_state.is_in_call,
        tencent_meeting_bundle_id: bundle_id,
        tencent_meeting_window_count: tencent_windows.len(),
        tencent_meeting_active_window: active_window,
        displays: display_infos,
        tencent_windows,
        audio_inputs,
        shareable_windows,
        error,
    }
}

pub fn inspect_environment(meeting_state: &TencentMeetingState) -> EnvironmentSnapshot {
    let displays = enumerate_displays();
    let windows = enumerate_windows();
    let audio_inputs = crate::audio::list_input_devices();
    let mic_perm = if audio_inputs.is_empty() {
        "unknown".to_string()
    } else {
        "authorized".to_string()
    };
    build_environment_snapshot(meeting_state, &displays, &windows, audio_inputs, mic_perm, None)
}

pub fn best_display_for_tencent_windows<'a>(
    tencent_windows: &[MeetingWindowCandidate],
    displays: &'a [DisplayCandidate],
) -> Option<&'a DisplayCandidate> {
    let pids: HashSet<u32> = tencent_windows.iter().map(|w| w.owner_pid).collect();
    let empty = HashSet::new();
    let best_win = select_best_meeting_room_candidate(tencent_windows, &pids, &empty).or_else(|| {
        tencent_windows
            .iter()
            .filter(|w| w.window_layer == 0 && w.width >= 160.0 && w.height >= 120.0)
            .max_by(|a, b| a.area().total_cmp(&b.area()))
    });
    if let Some(w) = best_win {
        return best_display_for_rect(w.frame(), displays);
    }
    displays.iter().find(|d| d.is_main).or(displays.first())
}

pub fn index_windows_by_id(
    windows: &[MeetingWindowCandidate],
) -> HashMap<u32, &MeetingWindowCandidate> {
    windows.iter().map(|w| (w.window_id, w)).collect()
}

// ---------------- Native Windows Win32 Implementation ----------------

#[cfg(windows)]
mod win32_impl {
    use super::*;
    use std::ffi::OsString;
    use std::mem::size_of;
    use std::os::windows::ffi::OsStringExt;
    use std::path::Path;

    use windows::core::PWSTR;
    use windows::Win32::Foundation::{CloseHandle, BOOL, HANDLE, HWND, LPARAM, RECT};
    use windows::Win32::Graphics::Dwm::{
        DwmGetWindowAttribute, DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS,
    };
    use windows::Win32::Graphics::Gdi::{
        EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFO,
    };
    use windows::Win32::UI::WindowsAndMessaging::MONITORINFOF_PRIMARY;
    use windows::Win32::System::Threading::{
        GetCurrentProcessId, OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32,
        PROCESS_QUERY_LIMITED_INFORMATION,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        EnumWindows, GetWindowLongW, GetWindowPlacement, GetWindowRect, GetWindowTextLengthW,
        GetWindowTextW, GetWindowThreadProcessId, IsIconic, IsWindowVisible, GWL_EXSTYLE,
        GWL_STYLE, WINDOWPLACEMENT, WS_CHILD, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT,
    };

    struct HandleGuard(HANDLE);
    impl Drop for HandleGuard {
        fn drop(&mut self) {
            if !self.0.is_invalid() {
                unsafe {
                    let _ = CloseHandle(self.0);
                }
            }
        }
    }

    pub fn enumerate_displays() -> Vec<DisplayCandidate> {
        let mut raw: Vec<(RectF, bool)> = Vec::new();
        unsafe extern "system" fn monitor_proc(
            hmon: HMONITOR,
            _hdc: HDC,
            _rc: *mut RECT,
            data: LPARAM,
        ) -> BOOL {
            let list = &mut *(data.0 as *mut Vec<(RectF, bool)>);
            let mut info = MONITORINFO {
                cbSize: size_of::<MONITORINFO>() as u32,
                ..Default::default()
            };
            if GetMonitorInfoW(hmon, &mut info).as_bool() {
                let r = info.rcMonitor;
                let w = (r.right - r.left) as f64;
                let h = (r.bottom - r.top) as f64;
                if w > 0.0 && h > 0.0 {
                    let is_main = (info.dwFlags & MONITORINFOF_PRIMARY) != 0;
                    list.push((RectF::new(r.left as f64, r.top as f64, w, h), is_main));
                }
            }
            BOOL(1)
        }

        unsafe {
            let ptr = &mut raw as *mut Vec<(RectF, bool)>;
            let _ = EnumDisplayMonitors(HDC::default(), None, Some(monitor_proc), LPARAM(ptr as isize));
        }

        // Deterministic ordering: primary monitor first, then left-to-right, top-to-bottom.
        raw.sort_by(|a, b| {
            b.1.cmp(&a.1)
                .then_with(|| a.0.x.total_cmp(&b.0.x))
                .then_with(|| a.0.y.total_cmp(&b.0.y))
        });

        raw.into_iter()
            .enumerate()
            .map(|(idx, (frame, is_main))| DisplayCandidate {
                display_id: (idx as u32) + 1,
                frame,
                is_main,
            })
            .collect()
    }

    fn is_dwm_cloaked(hwnd: HWND) -> bool {
        let mut cloaked: u32 = 0;
        let hr = unsafe {
            DwmGetWindowAttribute(
                hwnd,
                DWMWA_CLOAKED,
                &mut cloaked as *mut u32 as *mut _,
                size_of::<u32>() as u32,
            )
        };
        hr.is_ok() && cloaked != 0
    }

    fn window_rect(hwnd: HWND) -> Option<RECT> {
        let mut ext = RECT::default();
        let hr = unsafe {
            DwmGetWindowAttribute(
                hwnd,
                DWMWA_EXTENDED_FRAME_BOUNDS,
                &mut ext as *mut RECT as *mut _,
                size_of::<RECT>() as u32,
            )
        };
        if hr.is_ok() && ext.right > ext.left && ext.bottom > ext.top {
            return Some(ext);
        }
        let mut rc = RECT::default();
        if unsafe { GetWindowRect(hwnd, &mut rc) }.is_ok() && rc.right > rc.left && rc.bottom > rc.top {
            return Some(rc);
        }
        None
    }

    fn restored_or_current_window_rect(hwnd: HWND, is_iconic: bool) -> Option<RECT> {
        if is_iconic {
            let mut wp = WINDOWPLACEMENT {
                length: size_of::<WINDOWPLACEMENT>() as u32,
                ..Default::default()
            };
            if unsafe { GetWindowPlacement(hwnd, &mut wp) }.is_ok() {
                let nr = wp.rcNormalPosition;
                if (nr.right - nr.left) >= 200 && (nr.bottom - nr.top) >= 140 {
                    return Some(nr);
                }
            }
        }
        window_rect(hwnd)
    }

    fn window_title(hwnd: HWND) -> String {
        let len = unsafe { GetWindowTextLengthW(hwnd) };
        if len <= 0 {
            return String::new();
        }
        let mut buf = vec![0u16; (len as usize) + 1];
        let copied = unsafe { GetWindowTextW(hwnd, &mut buf) };
        if copied <= 0 {
            return String::new();
        }
        String::from_utf16_lossy(&buf[..copied as usize])
    }

    fn query_process_exe_name(pid: u32, cache: &mut HashMap<u32, String>) -> String {
        if let Some(existing) = cache.get(&pid) {
            return existing.clone();
        }
        let mut result = String::new();
        if let Ok(handle) = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) } {
            let _guard = HandleGuard(handle);
            let mut buf = vec![0u16; 512];
            let mut size = buf.len() as u32;
            if unsafe {
                QueryFullProcessImageNameW(
                    handle,
                    PROCESS_NAME_WIN32,
                    PWSTR(buf.as_mut_ptr()),
                    &mut size,
                )
            }
            .is_ok()
                && size > 0
            {
                let os = OsString::from_wide(&buf[..size as usize]);
                if let Some(fname) = Path::new(&os).file_name().and_then(|s| s.to_str()) {
                    result = fname.to_string();
                }
            }
        }
        cache.insert(pid, result.clone());
        result
    }

    fn friendly_app_name(exe_name: &str) -> String {
        let stem = Path::new(exe_name)
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or(exe_name);
        let lower = exe_name.to_ascii_lowercase();
        if lower == "wemeetapp.exe" || lower == "wemeet.exe" || lower == "tencentmeeting.exe" {
            return "腾讯会议".to_string();
        }
        if lower == "voovmeeting.exe" {
            return "VooV Meeting".to_string();
        }
        stem.to_string()
    }

    pub fn enumerate_windows() -> Vec<MeetingWindowCandidate> {
        struct EnumCtx {
            self_pid: u32,
            pid_cache: HashMap<u32, String>,
            results: Vec<MeetingWindowCandidate>,
        }

        let mut ctx = EnumCtx {
            self_pid: unsafe { GetCurrentProcessId() },
            pid_cache: HashMap::new(),
            results: Vec::with_capacity(64),
        };

        unsafe extern "system" fn enum_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
            let ctx = &mut *(lparam.0 as *mut EnumCtx);

            if !IsWindowVisible(hwnd).as_bool() {
                return BOOL(1);
            }

            let style = GetWindowLongW(hwnd, GWL_STYLE) as u32;
            if (style & WS_CHILD.0) != 0 {
                return BOOL(1);
            }

            let mut pid: u32 = 0;
            GetWindowThreadProcessId(hwnd, Some(&mut pid));
            if pid == 0 || pid == ctx.self_pid {
                return BOOL(1);
            }

            let exe_name = query_process_exe_name(pid, &mut ctx.pid_cache);
            let app_name = friendly_app_name(&exe_name);
            let is_tencent = matches_tencent_process(Some(&exe_name), Some(&app_name));
            let is_cloaked = is_dwm_cloaked(hwnd);
            if is_cloaked && !is_tencent {
                return BOOL(1);
            }

            let is_iconic = IsIconic(hwnd).as_bool();
            let rect = match restored_or_current_window_rect(hwnd, is_iconic) {
                Some(r) => r,
                None => return BOOL(1),
            };
            let width = (rect.right - rect.left) as f64;
            let height = (rect.bottom - rect.top) as f64;
            if width < 80.0 || height < 20.0 {
                return BOOL(1);
            }

            let title = window_title(hwnd);

            let ex_style = GetWindowLongW(hwnd, GWL_EXSTYLE) as u32;
            let is_topmost = (ex_style & WS_EX_TOPMOST.0) != 0;
            let is_tool = (ex_style & WS_EX_TOOLWINDOW.0) != 0;
            let is_transparent = (ex_style & WS_EX_TRANSPARENT.0) != 0;

            let window_layer = if is_tool
                || is_transparent
                || (is_topmost
                    && (is_self_share_overlay_title(&title)
                        || height <= 120.0
                        || title.trim().is_empty()))
            {
                1
            } else {
                0
            };

            let wid = hwnd.0 as usize as u32;
            ctx.results.push(MeetingWindowCandidate {
                window_id: wid,
                owner_pid: pid,
                window_layer,
                x: rect.left as f64,
                y: rect.top as f64,
                width,
                height,
                title,
                app_name,
                exe_name,
                is_on_screen: !is_iconic && !is_cloaked,
            });

            BOOL(1)
        }

        unsafe {
            let ptr = &mut ctx as *mut EnumCtx;
            let _ = EnumWindows(Some(enum_proc), LPARAM(ptr as isize));
        }

        ctx.results
    }
}

#[cfg(windows)]
pub fn enumerate_displays() -> Vec<DisplayCandidate> {
    win32_impl::enumerate_displays()
}

#[cfg(not(windows))]
pub fn enumerate_displays() -> Vec<DisplayCandidate> {
    vec![DisplayCandidate {
        display_id: 1,
        frame: RectF::new(0.0, 0.0, 1920.0, 1080.0),
        is_main: true,
    }]
}

#[cfg(windows)]
pub fn enumerate_windows() -> Vec<MeetingWindowCandidate> {
    win32_impl::enumerate_windows()
}

#[cfg(not(windows))]
pub fn enumerate_windows() -> Vec<MeetingWindowCandidate> {
    Vec::new()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_win(
        id: u32,
        pid: u32,
        layer: i32,
        x: f64,
        y: f64,
        w: f64,
        h: f64,
        title: &str,
        exe: &str,
        on_screen: bool,
    ) -> MeetingWindowCandidate {
        MeetingWindowCandidate {
            window_id: id,
            owner_pid: pid,
            window_layer: layer,
            x,
            y,
            width: w,
            height: h,
            title: title.to_string(),
            app_name: exe.to_string(),
            exe_name: exe.to_string(),
            is_on_screen: on_screen,
        }
    }

    #[test]
    fn filters_lobby_and_selects_meeting_room_window() {
        let pids: HashSet<u32> = [100].into_iter().collect();
        let wins = vec![
            mk_win(1, 100, 0, 0.0, 0.0, 380.0, 620.0, "腾讯会议", "wemeetapp.exe", true),
            mk_win(2, 100, 0, 100.0, 100.0, 600.0, 500.0, "登录腾讯会议", "wemeetapp.exe", true),
            mk_win(3, 100, 1, 500.0, 0.0, 360.0, 48.0, "悬浮条", "wemeetapp.exe", true),
            mk_win(
                4,
                100,
                0,
                50.0,
                50.0,
                1280.0,
                720.0,
                "产品评审 123-456-789",
                "wemeetapp.exe",
                true,
            ),
        ];

        let lobby = identify_lobby_window_ids(&wins, &pids);
        assert!(lobby.contains(&2));
        assert!(!lobby.contains(&4));

        let best = select_best_meeting_room_candidate(&wins, &pids, &HashSet::new()).unwrap();
        assert_eq!(best.window_id, 4);
    }

    #[test]
    fn picks_tencent_meeting_room_over_larger_chinese_home_lobby() {
        // Real-world regression captured on 2026-12-22:
        // Lobby window ("腾讯会议", 1403x840) was stretched larger than the real 1280x720
        // meeting room ("TencentMeeting"), alongside "全部会议" (600x667) and "" (500x500).
        let pids: HashSet<u32> = [80005].into_iter().collect();
        let wins = vec![
            mk_win(559121, 80005, 0, 162.0, 134.0, 1403.0, 840.0, "腾讯会议", "腾讯会议", false),
            mk_win(559123, 80005, 0, 0.0, 397.0, 1280.0, 720.0, "TencentMeeting", "腾讯会议", false),
            mk_win(559353, 80005, 0, 564.0, 214.0, 600.0, 667.0, "全部会议", "腾讯会议", false),
            mk_win(559119, 80005, 0, 0.0, 617.0, 500.0, 500.0, "", "腾讯会议", false),
        ];

        assert!(!has_meeting_topic_or_id("全部会议"));
        let lobby = identify_lobby_window_ids(&wins, &pids);
        assert!(lobby.contains(&559121), "Home lobby '腾讯会议' must be identified as lobby");
        assert!(lobby.contains(&559353), "Aux window '全部会议' must be identified as lobby");
        assert!(lobby.contains(&559119), "Small empty helper window must be identified as lobby");
        assert!(!lobby.contains(&559123), "Real room 'TencentMeeting' must NOT be blacklisted");

        let best = select_best_meeting_room_candidate(&wins, &pids, &lobby).unwrap();
        assert_eq!(best.window_id, 559123);
    }

    #[test]
    fn detects_self_screen_share_shared_app_window_and_display_fallback() {
        let displays = vec![DisplayCandidate {
            display_id: 1,
            frame: RectF::new(0.0, 0.0, 1920.0, 1080.0),
            is_main: true,
        }];
        let lobby: HashSet<u32> = [1].into_iter().collect();

        // Scenario A: green border matches VS Code window tightly (IoU >= 0.80)
        let tencent_wins = vec![
            mk_win(1, 100, 0, 0.0, 0.0, 460.0, 640.0, "腾讯会议", "wemeetapp.exe", true),
            mk_win(10, 100, 1, 700.0, 10.0, 380.0, 44.0, "正在共享屏幕", "wemeetapp.exe", true),
            mk_win(11, 100, 1, 100.0, 100.0, 1200.0, 760.0, "", "wemeetapp.exe", true),
        ];
        let mut all_wins = tencent_wins.clone();
        all_wins.push(mk_win(
            55,
            200,
            0,
            102.0,
            102.0,
            1196.0,
            756.0,
            "architecture.rs - VS Code",
            "Code.exe",
            true,
        ));

        let target = detect_self_screen_share_target(
            &tencent_wins,
            &all_wins,
            &displays,
            &lobby,
            Some(4),
            true,
        );
        assert_eq!(
            target,
            Some(SelfScreenShareTarget::SharedAppWindow(
                55,
                "architecture.rs - VS Code".to_string()
            ))
        );

        // Scenario B: full-screen share overlay -> falls back to display 1
        let tencent_full_share = vec![
            mk_win(1, 100, 0, 0.0, 0.0, 460.0, 640.0, "腾讯会议", "wemeetapp.exe", true),
            mk_win(10, 100, 1, 700.0, 10.0, 380.0, 44.0, "正在共享屏幕", "wemeetapp.exe", true),
        ];
        let target2 = detect_self_screen_share_target(
            &tencent_full_share,
            &tencent_full_share,
            &displays,
            &lobby,
            Some(4),
            true,
        );
        assert_eq!(target2, Some(SelfScreenShareTarget::SharedDisplay(1)));
    }

    #[test]
    fn recognizes_nine_digit_meeting_ids_and_remote_viewing() {
        assert!(contains_nine_digit_meeting_id("腾讯会议 987-654-321"));
        assert!(!contains_nine_digit_meeting_id("2026年周会"));
        assert!(is_screen_share_title("正在查看张三的共享屏幕"));
        assert!(!is_self_share_overlay_title("正在查看张三的共享屏幕"));
        assert!(!is_self_share_overlay_title("正在讲话: 共享中心-张三"));
        assert!(is_self_share_overlay_title("您正在共享屏幕 - 停止共享"));
    }

    #[test]
    fn stays_on_meeting_room_when_switching_spaces_with_floating_speaker_pill() {
        let displays = vec![DisplayCandidate {
            display_id: 1,
            frame: RectF::new(0.0, 0.0, 1920.0, 1080.0),
            is_main: true,
        }];
        let lobby: HashSet<u32> = [559121].into_iter().collect();

        // Scenario 1a: Untitled 230x68 active-speaker pill in top-right corner while room is off-screen
        let wins_untitled_pill = vec![
            mk_win(559121, 80005, 0, 162.0, 134.0, 1403.0, 840.0, "腾讯会议", "腾讯会议", false),
            mk_win(559123, 80005, 0, 0.0, 397.0, 1280.0, 720.0, "TencentMeeting", "腾讯会议", false),
            mk_win(559900, 80005, 1, 1660.0, 40.0, 230.0, 68.0, "", "腾讯会议", true),
        ];
        assert_eq!(
            detect_self_screen_share_target(
                &wins_untitled_pill,
                &wins_untitled_pill,
                &displays,
                &lobby,
                Some(559123),
                true,
            ),
            Some(SelfScreenShareTarget::MeetingWindow(559123))
        );

        // Scenario 1b: Titled speaker pill dragged to top-center + speaker name containing "共享"
        let wins_top_center_pill = vec![
            mk_win(559121, 80005, 0, 162.0, 134.0, 1403.0, 840.0, "腾讯会议", "腾讯会议", false),
            mk_win(559123, 80005, 0, 0.0, 397.0, 1280.0, 720.0, "TencentMeeting", "腾讯会议", false),
            mk_win(559901, 80005, 1, 845.0, 12.0, 230.0, 68.0, "正在讲话: 共享中心-张三", "腾讯会议", true),
        ];
        assert_eq!(
            detect_self_screen_share_target(
                &wins_top_center_pill,
                &wins_top_center_pill,
                &displays,
                &lobby,
                Some(559123),
                true,
            ),
            Some(SelfScreenShareTarget::MeetingWindow(559123))
        );
    }

    #[test]
    fn minimized_mini_pip_without_sharing_never_switches_to_desktop() {
        let displays = vec![DisplayCandidate {
            display_id: 1,
            frame: RectF::new(0.0, 0.0, 1920.0, 1080.0),
            is_main: true,
        }];
        let lobby: HashSet<u32> = [559121].into_iter().collect();

        // Main room collapsed to floating mini-video PiP (320x200) + speaker pill (230x68), NOT sharing
        let wins = vec![
            mk_win(559121, 80005, 0, 162.0, 134.0, 1403.0, 840.0, "腾讯会议", "腾讯会议", false),
            mk_win(559902, 80005, 1, 1560.0, 80.0, 320.0, 200.0, "", "腾讯会议", true),
            mk_win(559903, 80005, 1, 1660.0, 20.0, 230.0, 68.0, "", "腾讯会议", true),
        ];
        assert_eq!(
            detect_self_screen_share_target(&wins, &wins, &displays, &lobby, Some(559123), true),
            None
        );
    }

    #[test]
    fn detects_untitled_share_dock_at_bottom_and_collapsed_top_strip() {
        let displays = vec![DisplayCandidate {
            display_id: 1,
            frame: RectF::new(0.0, 0.0, 1920.0, 1080.0),
            is_main: true,
        }];
        let lobby: HashSet<u32> = [1].into_iter().collect();

        // Expanded 10-button untitled share dock dragged to bottom of screen (y=980)
        let wins_bottom_dock = vec![
            mk_win(1, 100, 0, 0.0, 0.0, 460.0, 640.0, "腾讯会议", "wemeetapp.exe", false),
            mk_win(20, 100, 1, 680.0, 980.0, 560.0, 54.0, "", "wemeetapp.exe", true),
        ];
        assert_eq!(
            detect_self_screen_share_target(
                &wins_bottom_dock,
                &wins_bottom_dock,
                &displays,
                &lobby,
                Some(4),
                true,
            ),
            Some(SelfScreenShareTarget::SharedDisplay(1))
        );

        // Collapsed thin top-edge share strip (280x26 at y=4)
        let wins_collapsed_strip = vec![
            mk_win(1, 100, 0, 0.0, 0.0, 460.0, 640.0, "腾讯会议", "wemeetapp.exe", false),
            mk_win(21, 100, 1, 820.0, 4.0, 280.0, 26.0, "", "wemeetapp.exe", true),
        ];
        assert_eq!(
            detect_self_screen_share_target(
                &wins_collapsed_strip,
                &wins_collapsed_strip,
                &displays,
                &lobby,
                Some(4),
                true,
            ),
            Some(SelfScreenShareTarget::SharedDisplay(1))
        );
    }

    #[test]
    fn fullscreen_remote_share_watermark_overlay_does_not_trigger_self_share() {
        let displays = vec![DisplayCandidate {
            display_id: 1,
            frame: RectF::new(0.0, 0.0, 1920.0, 1080.0),
            is_main: true,
        }];
        let lobby: HashSet<u32> = [1].into_iter().collect();

        // Full-screen Tencent room window viewing colleague's screen share + untitled layer>0 watermark
        let wins = vec![
            mk_win(1, 100, 0, 0.0, 0.0, 460.0, 640.0, "腾讯会议", "wemeetapp.exe", false),
            mk_win(
                44,
                100,
                0,
                0.0,
                0.0,
                1920.0,
                1080.0,
                "正在查看张三的共享屏幕",
                "wemeetapp.exe",
                true,
            ),
            mk_win(45, 100, 1, 0.0, 0.0, 1920.0, 1080.0, "", "wemeetapp.exe", true),
        ];
        assert_eq!(
            detect_self_screen_share_target(&wins, &wins, &displays, &lobby, Some(44), true),
            Some(SelfScreenShareTarget::MeetingWindow(44))
        );
    }
}
