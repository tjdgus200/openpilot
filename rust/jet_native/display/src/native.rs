use crate::scene::{Anchor, Color, Painter, HEIGHT, WIDTH};
use jet_display::{CameraPreview, Reader, SNAPSHOT_PATH};
use std::{
    collections::BTreeSet,
    ffi::{c_char, c_int, c_void, CStr, CString},
    os::unix::ffi::OsStrExt,
    path::Path,
    ptr::NonNull,
};

#[repr(C)]
#[derive(Clone, Copy)]
struct Vec2(f32, f32);

#[repr(C)]
struct Rectangle(f32, f32, f32, f32);

#[repr(C)]
#[derive(Clone, Copy)]
struct Texture {
    id: u32,
    width: c_int,
    height: c_int,
    mipmaps: c_int,
    format: c_int,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Font {
    base_size: c_int,
    glyph_count: c_int,
    glyph_padding: c_int,
    texture: Texture,
    rectangles: *mut c_void,
    glyphs: *mut c_void,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Image {
    data: *mut c_void,
    width: c_int,
    height: c_int,
    mipmaps: c_int,
    format: c_int,
}

#[repr(C)]
struct TimeSpec {
    seconds: std::ffi::c_long,
    nanos: std::ffi::c_long,
}

#[link(name = "dl")]
extern "C" {
    fn dlopen(path: *const c_char, flags: c_int) -> *mut c_void;
    fn dlsym(handle: *mut c_void, name: *const c_char) -> *mut c_void;
    fn dlclose(handle: *mut c_void) -> c_int;
    fn dlerror() -> *const c_char;
}

extern "C" {
    fn clock_gettime(clock: c_int, value: *mut TimeSpec) -> c_int;
}

pub fn monotonic() -> Result<f64, String> {
    let mut time = TimeSpec {
        seconds: 0,
        nanos: 0,
    };
    // Linux CLOCK_MONOTONIC is the same clock as the Python HUD relay.
    if unsafe { clock_gettime(1, &mut time) } != 0 {
        return Err(std::io::Error::last_os_error().to_string());
    }
    Ok(time.seconds as f64 + time.nanos as f64 / 1e9)
}

pub(super) struct Library(NonNull<c_void>);

impl Library {
    pub(super) fn open(path: &CStr) -> Result<Self, String> {
        NonNull::new(unsafe { dlopen(path.as_ptr(), 2) })
            .map(Self)
            .ok_or_else(|| {
                let error = unsafe { dlerror() };
                if error.is_null() {
                    "could not load raylib".into()
                } else {
                    unsafe { CStr::from_ptr(error) }
                        .to_string_lossy()
                        .into_owned()
                }
            })
    }
}

impl Drop for Library {
    fn drop(&mut self) {
        unsafe {
            dlclose(self.0.as_ptr());
        }
    }
}

pub(super) fn lookup(library: &Library, name: *const c_char) -> *mut c_void {
    unsafe { dlsym(library.0.as_ptr(), name) }
}
macro_rules! load_api {
    (struct $api:ident; $( $field:ident: $name:literal ( $( $arg:ty ),* ) $( -> $ret:ty )? ; )*) => {
        struct $api {
            $( $field: unsafe extern "C" fn( $( $arg ),* ) $( -> $ret )?, )*
            _library: Library,
        }
        impl $api {
            fn load(library: Library) -> Result<Self, String> {
                $(
                    let name = concat!($name, "\0");
                    let address = $crate::native::lookup(&library, name.as_ptr().cast());
                    if address.is_null() {
                        return Err(format!("missing raylib symbol {}", $name));
                    }
                    // Every pointer names the exact C entry point and uses its
                    // raylib public-header ABI. Library outlives all pointers.
                    let $field = unsafe { std::mem::transmute::<*mut c_void,
                        unsafe extern "C" fn( $( $arg ),* ) $( -> $ret )?>(address) };
                )*
                Ok(Self { $( $field, )* _library: library })
            }
        }
    }
}

pub(super) use load_api;

load_api! {
    struct Raylib;
    configure: "SetConfigFlags"(u32);
    init_window: "InitWindow"(c_int, c_int, *const c_char);
    is_window_ready: "IsWindowReady"() -> bool;
    should_close: "WindowShouldClose"() -> bool;
    close_window: "CloseWindow"();
    set_target_fps: "SetTargetFPS"(c_int);
    load_font_ex: "LoadFontEx"(*const c_char, c_int, *mut c_int, c_int) -> Font;
    default_font: "GetFontDefault"() -> Font;
    unload_font: "UnloadFont"(Font);
    flush: "rlDrawRenderBatchActive"();
    capture: "LoadImageFromScreen"() -> Image;
    jpeg_image: "LoadImageFromMemory"(*const c_char, *const u8, c_int) -> Image;
    texture_from_image: "LoadTextureFromImage"(Image) -> Texture;
    texture_filter: "SetTextureFilter"(Texture, c_int);
    texture: "DrawTexturePro"(Texture, Rectangle, Rectangle, Vec2, f32, Color);
    unload_texture: "UnloadTexture"(Texture);
    unload_image: "UnloadImage"(Image);
    export_image: "ExportImage"(Image, *const c_char) -> bool;
    push: "rlPushMatrix"();
    scale: "rlScalef"(f32, f32, f32);
    translate: "rlTranslatef"(f32, f32, f32);
    pop: "rlPopMatrix"();
    begin: "BeginDrawing"();
    end: "EndDrawing"();
    rectangle: "DrawRectangle"(c_int, c_int, c_int, c_int, Color);
    gradient: "DrawRectangleGradientH"(c_int, c_int, c_int, c_int, Color, Color);
    triangle: "DrawTriangle"(Vec2, Vec2, Vec2, Color);
    circle: "DrawCircleV"(Vec2, f32, Color);
    line: "DrawLineEx"(Vec2, Vec2, f32, Color);
    measure: "MeasureTextEx"(Font, *const c_char, f32, f32) -> Vec2;
    text: "DrawTextEx"(Font, *const c_char, Vec2, f32, f32, Color);
}

const BASE_GLYPHS: &str = "°·…’즉시 직접 운전하세요오픈파일럿 사용 불가시작 대기 중시스템 응답 없음기기를 재부팅하세요후진차량 후방 카메라와 주변을 확인하세요옆 물체콤마 데이터 연결 대기 · 차량 정보 없음네이티브 시험 화면에서 지원하지 않는 모드배터리최고최저편차증가출력냉각수조향 요구량 높음전방 주시, 조향 요구량 높음카메라 영상 연결 대기조향각 한계직접 조향하세요";

struct Window {
    api: Raylib,
    font_path: CString,
    font: Option<Font>,
    glyphs: BTreeSet<c_int>,
}

impl Window {
    fn open(
        font: &Path,
        library: Option<&Path>,
        fps: i32,
        height: i32,
        hidden: bool,
    ) -> Result<Self, String> {
        if !font.is_file() {
            return Err("an existing HUD font is required".into());
        }
        let font_path = CString::new(font.as_os_str().as_bytes()).map_err(|e| e.to_string())?;
        let library = if let Some(path) = library {
            if !path.is_absolute() {
                return Err("--raylib requires an absolute shared-library path".into());
            }
            CString::new(path.as_os_str().as_bytes()).map_err(|e| e.to_string())?
        } else {
            CString::new("libraylib.so").expect("constant")
        };
        let api = Raylib::load(Library::open(&library)?)?;
        unsafe {
            if hidden {
                (api.configure)(0x80);
            }
            (api.init_window)(WIDTH, height, c"PV5 Jetson HUD preview".as_ptr());
            if !(api.is_window_ready)() {
                return Err("raylib display initialization failed".into());
            }
            (api.set_target_fps)(fps);
        }
        let mut window = Self {
            api,
            font_path,
            font: None,
            glyphs: BTreeSet::new(),
        };
        window.ensure_glyphs("")?;
        Ok(window)
    }

    fn ensure_glyphs(&mut self, text: &str) -> Result<(), String> {
        if self.font.is_some() && text.chars().all(|c| self.glyphs.contains(&(c as c_int))) {
            return Ok(());
        }
        let mut set = (32..=126)
            .chain(BASE_GLYPHS.chars().map(|c| c as c_int))
            .collect::<BTreeSet<_>>();
        if self.glyphs.len() <= 1000 {
            set.extend(self.glyphs.iter().copied());
        }
        set.extend(text.chars().map(|c| c as c_int));
        let mut codepoints = set.iter().copied().collect::<Vec<_>>();
        let font = unsafe {
            (self.api.load_font_ex)(
                self.font_path.as_ptr(),
                52,
                codepoints.as_mut_ptr(),
                codepoints.len() as c_int,
            )
        };
        if font.texture.id == 0
            || font.texture.id == unsafe { (self.api.default_font)() }.texture.id
        {
            return Err("raylib failed to load the HUD font".into());
        }
        if let Some(old) = self.font.replace(font) {
            unsafe {
                (self.api.unload_font)(old);
            }
        }
        self.glyphs = set;
        Ok(())
    }
}

impl Drop for Window {
    fn drop(&mut self) {
        unsafe {
            if let Some(font) = self.font.take() {
                (self.api.unload_font)(font);
            }
            (self.api.close_window)();
        }
    }
}

impl Painter for Window {
    fn camera(&mut self, frame: &CameraPreview, [x, y, width, height]: [f32; 4]) -> bool {
        let image = unsafe {
            (self.api.jpeg_image)(
                c".jpg".as_ptr(),
                frame.jpeg.as_ptr(),
                frame.jpeg.len() as c_int,
            )
        };
        if image.data.is_null() {
            return false;
        }
        if (image.width, image.height) != (384, 240) {
            unsafe {
                (self.api.unload_image)(image);
            }
            return false;
        }
        let texture = unsafe { (self.api.texture_from_image)(image) };
        unsafe {
            (self.api.unload_image)(image);
        }
        if texture.id == 0 {
            return false;
        }
        let (source_w, source_h) = (
            f32::from(frame.source_width),
            f32::from(frame.source_height),
        );
        let zoom = (width / source_w).max(height / source_h) * frame.zoom_factor;
        let fraction_x = (width / (source_w * zoom)).min(1.0);
        let fraction_y = (height / (source_h * zoom)).min(1.0);
        // Zero-calibration preview, centered horizontally and biased down by
        // the original 0.75 vertical crop. Clip in texture coordinates.
        let source = Rectangle(
            384.0 * (1.0 - fraction_x) * 0.5,
            240.0 * (1.0 - fraction_y) * 0.75,
            384.0 * fraction_x,
            240.0 * fraction_y,
        );
        unsafe {
            (self.api.texture_filter)(texture, 1);
            (self.api.texture)(
                texture,
                source,
                Rectangle(x, y, width, height),
                Vec2(0.0, 0.0),
                0.0,
                Color(255, 255, 255, 255),
            );
            (self.api.flush)();
            (self.api.unload_texture)(texture);
        }
        true
    }
    fn rect(&mut self, x: f32, y: f32, w: f32, h: f32, color: Color) {
        unsafe {
            (self.api.rectangle)(x as i32, y as i32, w as i32, h as i32, color);
        }
    }

    fn gradient(&mut self, x: f32, y: f32, w: f32, h: f32, left: Color, right: Color) {
        unsafe {
            (self.api.gradient)(x as i32, y as i32, w as i32, h as i32, left, right);
        }
    }

    fn triangle(&mut self, [a, b, c]: [[f32; 2]; 3], color: Color) {
        unsafe {
            (self.api.triangle)(Vec2(a[0], a[1]), Vec2(b[0], b[1]), Vec2(c[0], c[1]), color);
        }
    }

    fn circle(&mut self, x: f32, y: f32, radius: f32, color: Color) {
        unsafe {
            (self.api.circle)(Vec2(x, y), radius, color);
        }
    }

    fn line(&mut self, from: [f32; 2], to: [f32; 2], thickness: f32, color: Color) {
        unsafe {
            (self.api.line)(Vec2(from[0], from[1]), Vec2(to[0], to[1]), thickness, color);
        }
    }

    fn measure(&self, text: &str, size: f32) -> f32 {
        let Ok(text) = CString::new(text) else {
            return 0.0;
        };
        let font = self.font.expect("window has loaded font");
        unsafe { (self.api.measure)(font, text.as_ptr(), size, 0.0) }.0
    }

    fn text(
        &mut self,
        text: &str,
        x: f32,
        y: f32,
        size: f32,
        max_width: f32,
        anchor: Anchor,
        color: Color,
    ) {
        if text.is_empty() {
            return;
        }
        let Ok(text) = CString::new(text) else {
            return;
        };
        let font = self.font.expect("window has loaded font");
        unsafe {
            let mut size = size;
            let mut dimensions = (self.api.measure)(font, text.as_ptr(), size, 0.0);
            if dimensions.0 > max_width {
                size *= max_width / dimensions.0;
                dimensions = (self.api.measure)(font, text.as_ptr(), size, 0.0);
            }
            let left = match anchor {
                Anchor::Left => x,
                Anchor::Center => x - dimensions.0 / 2.0,
                Anchor::Right => x - dimensions.0,
            };
            (self.api.text)(
                font,
                text.as_ptr(),
                Vec2(left, y - dimensions.1 / 2.0),
                size,
                0.0,
                color,
            );
        }
    }
}

pub fn run(
    packet: Option<&Path>,
    font: &Path,
    raylib: Option<&Path>,
    fps: i32,
) -> Result<(), String> {
    let mut window = Window::open(font, raylib, fps, HEIGHT, false)?;
    let mut reader = Reader::default();
    let path = packet.unwrap_or_else(|| Path::new(SNAPSHOT_PATH));
    while !unsafe { (window.api.should_close)() } {
        let frame = reader.read(path, monotonic()?);
        if let Some(alert) = &frame.alert {
            window.ensure_glyphs(&format!("{}{}", alert.title, alert.detail))?;
        }
        unsafe {
            (window.api.begin)();
        }
        crate::scene::draw(&mut window, &frame);
        unsafe {
            (window.api.end)();
        }
    }
    Ok(())
}

fn draw_frame(window: &mut Window, frame: &jet_display::Frame, height: i32) -> Result<(), String> {
    if let Some(alert) = &frame.alert {
        window.ensure_glyphs(&format!("{}{}", alert.title, alert.detail))?;
    }
    unsafe {
        (window.api.begin)();
        (window.api.push)();
        (window.api.scale)(1.0, height as f32 / HEIGHT as f32, 1.0);
        if frame.mirror {
            (window.api.translate)(WIDTH as f32, 0.0, 0.0);
            (window.api.scale)(-1.0, 1.0, 1.0);
        }
    }
    crate::scene::draw(window, frame);
    unsafe {
        (window.api.pop)();
    }
    Ok(())
}

struct Captured<'a> {
    api: &'a Raylib,
    image: Image,
}

impl Drop for Captured<'_> {
    fn drop(&mut self) {
        unsafe {
            (self.api.unload_image)(self.image);
        }
    }
}

impl Captured<'_> {
    fn rgba(&self, height: i32) -> Result<&[u8], String> {
        if self.image.data.is_null()
            || self.image.width != WIDTH
            || self.image.height != height
            || self.image.format != 7
        {
            return Err("raylib framebuffer is not a complete RGBA8 image".into());
        }
        Ok(unsafe {
            std::slice::from_raw_parts(self.image.data.cast(), (WIDTH * height * 4) as usize)
        })
    }
}

pub fn capture(
    packet: &Path,
    now: f64,
    font: &Path,
    raylib: Option<&Path>,
    output: &Path,
    camera_preview: bool,
) -> Result<(), String> {
    if output.exists() {
        return Err("capture output already exists".into());
    }
    let mut window = Window::open(font, raylib, 10, HEIGHT, true)?;
    let mut reader = if camera_preview {
        Reader::with_camera_preview()
    } else {
        Reader::default()
    };
    let frame = reader.read(packet, now);
    draw_frame(&mut window, &frame, HEIGHT)?;
    let captured = Captured {
        api: &window.api,
        image: unsafe {
            (window.api.flush)();
            (window.api.capture)()
        },
    };
    unsafe {
        (window.api.end)();
    }
    captured.rgba(HEIGHT)?;
    let output = CString::new(output.as_os_str().as_bytes()).map_err(|e| e.to_string())?;
    if !unsafe { (window.api.export_image)(captured.image, output.as_ptr()) } {
        return Err("raylib capture failed".into());
    }
    Ok(())
}

pub fn run_panel(font: &Path, raylib: Option<&Path>, jpeg: &Path, fps: i32) -> Result<(), String> {
    use crate::usb::{JpegEncoder, Panel, PANEL_HEIGHT};
    let path = Path::new(SNAPSHOT_PATH);
    let mut reader = Reader::default();
    let initial = reader.read(path, monotonic()?);
    // Fail closed before taking USB ownership. Bench transport deliberately
    // requires a manual brightness because camera-based auto isn't ported.
    if !initial.dashboard_supported || initial.speed.is_none() || initial.brightness.is_none() {
        return Err("TURZX preview requires fresh PV5, onroad battery mode without camera, and manual brightness".into());
    }
    let mut window = Window::open(font, raylib, fps, PANEL_HEIGHT, true)?;
    let mut encoder = JpegEncoder::open(jpeg)?;
    let mut panel = Panel::open(fps as u8)?;
    let mut media = jet_display::media::MediaPump::open().map_err(|e| e.to_string())?;
    let mut next_status = 0.0;
    while !unsafe { (window.api.should_close)() } {
        let frame = reader.read(path, monotonic()?);
        if frame.packet_fresh && (!frame.dashboard_supported || frame.brightness.is_none()) {
            return Err("unsupported panel settings received".into());
        }
        draw_frame(&mut window, &frame, PANEL_HEIGHT)?;
        let captured = Captured {
            api: &window.api,
            image: unsafe {
                (window.api.flush)();
                (window.api.capture)()
            },
        };
        unsafe {
            (window.api.end)();
        }
        media.drain().map_err(|e| e.to_string())?;
        let encoded = encoder.encode(captured.rgba(PANEL_HEIGHT)?, WIDTH, PANEL_HEIGHT)?;
        // Prefer a changed urgent frame over submitting a just-encoded stale
        // warning or stale vehicle display. Do not queue encoded display work.
        let current = reader.read(path, monotonic()?);
        let is_critical = |f: &jet_display::Frame| f.alert.as_ref().is_some_and(|a| a.status == 2);
        let same_alert = match (&frame.alert, &current.alert) {
            (Some(a), Some(b)) => {
                a.status == b.status
                    && a.kind == b.kind
                    && a.title == b.title
                    && a.detail == b.detail
            }
            (None, None) => true,
            _ => false,
        };
        if !same_alert
            || frame.packet_fresh != current.packet_fresh
            || frame.speed.is_some() != current.speed.is_some()
            || frame.gear != current.gear
            || frame.ldw != current.ldw
            || frame.bsd != current.bsd
            || frame.dashboard_supported != current.dashboard_supported
        {
            continue;
        }
        panel.frame(encoded)?;
        let brightness = if is_critical(&current)
            || current.ldw.contains(&true)
            || (0..2).any(|side| current.bsd[side] && current.blink[side])
        {
            100
        } else {
            current.brightness.or(initial.brightness).unwrap_or(80)
        };
        panel.settings(brightness, current.orientation)?;
        let sent_at = monotonic()?;
        if sent_at >= next_status {
            publish_panel_status(
                Path::new("/dev/shm/carrot-jetlink-hud-status.json"),
                sent_at,
            )?;
            next_status = sent_at + 1.0;
        }
    }
    Ok(())
}

fn publish_panel_status(path: &Path, now: f64) -> Result<(), String> {
    use std::fs::{self, OpenOptions};
    use std::io::Write;
    let temp = path.with_extension(format!("tmp.{}", std::process::id()));
    let mut writer = OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&temp)
        .map_err(|e| format!("panel heartbeat: {e}"))?;
    let payload = serde_json::json!({"updated": now, "map_requested": false});
    let written = writer.write_all(payload.to_string().as_bytes());
    drop(writer);
    if let Err(error) = written.and_then(|_| fs::rename(&temp, path)) {
        let _ = fs::remove_file(temp);
        return Err(format!("panel heartbeat: {error}"));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn panel_status_is_atomically_replaced_with_finite_sender_clock() {
        let path = std::env::temp_dir().join(format!(
            "jet-display-test-status-{}.json",
            std::process::id()
        ));
        let initial = monotonic().unwrap();
        publish_panel_status(&path, initial).unwrap();
        let later = monotonic().unwrap();
        publish_panel_status(&path, later).unwrap();
        let bytes = std::fs::read(&path).unwrap();
        std::fs::remove_file(&path).unwrap();
        let status: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
        let stamp = status["updated"].as_f64().unwrap();
        assert!((initial..=monotonic().unwrap()).contains(&stamp));
        assert_eq!(status["map_requested"], false);
        assert!(!path
            .with_extension(format!("tmp.{}", std::process::id()))
            .exists());
    }
}
