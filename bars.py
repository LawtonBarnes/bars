#!/usr/bin/env python3
"""NTSC composite test pattern generator for Raspberry Pi.

Run as `bars` at the console. Screen updates are written directly into
/dev/fb0's memory rather than through SDL/DRM: the vc4-fkms-v3d driver
rejects the async page flips SDL issues on every flip() call, and
whatever fallback that triggers is disruptive enough to blank the
picture for about a second on every single update, on both composite
and HDMI. Direct framebuffer writes avoid that entirely -- but taking
a real KMS display (as SDL's kmsdrm driver does, to read the keyboard)
would mean *our own* buffer is what's scanned out, hiding the fb0
writes completely. So pygame here runs fully headless (SDL_VIDEODRIVER
=dummy, no display.set_mode on real hardware) purely to build surfaces
and render fonts, and the keyboard is read directly via evdev instead.
"""
import array
import configparser
import fcntl
import math
import mmap
import json
import os
import selectors
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import evdev
import numpy as np
from evdev import ecodes

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "alsa")

import pygame  # noqa: E402  (must come after SDL env vars are set)

VERSION = "1.8"

BASE_DIR = Path(__file__).resolve().parent
PATTERN_DIR = BASE_DIR / "patterns"
FONT_PATH = BASE_DIR / "VCR_OSD_MONO_1.001.ttf"
SETTINGS_PATH = BASE_DIR / "settings.ini"
SPLASH_PATH = BASE_DIR / "splash.png"  # optional -- see show_splash()
SPLASH_SECONDS = 5.0
LOGO_PATH = BASE_DIR / "metalshop-logo.png"  # ABOUT screen -- see draw_about_screen()

# SD draws on a 720x480 canvas, shown 4:3 (the composite CRTs' non-square
# pixels). HD draws on 1920x1080 (square pixels, 16:9) with its own
# patterns. settings.ini `display` picks: auto (HD on a 16:9 screen when
# patterns-hd/ has patterns), sd, or hd. FrameBuffer.write_surface()
# fits either canvas to the screen at its own aspect, so SD on a 16:9
# screen is pillarboxed in black and never stretched.
FRAME_W, FRAME_H = 720, 480
HD_FRAME_W, HD_FRAME_H = 1920, 1080
HD_PATTERN_DIR = BASE_DIR / "patterns-hd"
WIDE_ASPECT = 1.6  # a framebuffer or canvas at least this wide counts as 16:9
DISPLAY_MODES = ("auto", "sd", "hd")
DEFAULT_CUSTOM_TEXT = "CUSTOM TEXT"

ORANGE = (0xFF, 0xA5, 0x00)
WHITE = (255, 255, 255)
BLACK = (0, 0, 0)

OVERLAY_CYCLE = [None, "ip", "hostname", "custom"]
POWER_OPTIONS = ["NO", "YES", "RESTART"]
MOUSE_MOVE_THRESHOLD = 12  # cumulative REL_X/REL_Y units before it counts as one direction press
ABS_CENTER = 127  # cheap USB gamepad D-pad: ABS_X/ABS_Y rest at 127, jump to 0/255 at full deflection
ABS_DEADZONE = 40

# See menu.py -- Home exits with this so menu.py's launch_app() knows to
# hand off to Health Monitor instead of redrawing its own app list.
EXIT_GOTO_HOME = 42

TONE_HZ = 1000
TONE_SAMPLE_RATE = 48000
TONE_AMPLITUDE = 32767  # full-scale 16-bit signed == 0 dBFS

KDSETMODE = 0x4B3A
KD_TEXT = 0x00
KD_GRAPHICS = 0x01


def load_pattern_paths(hd=False):
    if hd:
        return sorted(HD_PATTERN_DIR.glob("BARS-HD_*.png"))
    paths = sorted(PATTERN_DIR.glob("BARS_*.png"))
    if not paths:
        sys.exit(f"No patterns found in {PATTERN_DIR}")
    return paths


def get_display_setting():
    parser = configparser.ConfigParser()
    parser.read(SETTINGS_PATH)
    mode = parser.get("bars", "display", fallback="auto").strip().lower()
    return mode if mode in DISPLAY_MODES else "auto"


def display_aspect(width, height):
    """How a canvas or framebuffer of this size looks on its screen:
    anything at least WIDE_ASPECT is 16:9, everything else is a 4:3 CRT
    (720x480 composite included, despite its 3:2 pixel grid)."""
    return 16 / 9 if width / height >= WIDE_ASPECT else 4 / 3


def get_ip_address():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "NO NETWORK"
    finally:
        s.close()


def get_hostname():
    return socket.gethostname()


def get_custom_text():
    # Re-read on every call (rather than caching at startup) so edits to
    # settings.ini show up next time 'C' is pressed, no restart needed.
    parser = configparser.ConfigParser()
    parser.read(SETTINGS_PATH)
    return parser.get("bars", "custom_text", fallback=DEFAULT_CUSTOM_TEXT)


def find_keyboard_devices():
    # A "keyboard" here means any device with an EV_KEY capability, not just
    # full keyboards (KEY_A). Remote controls and other HID composite
    # devices split themselves across several /dev/input nodes -- e.g. the
    # 2.4G remote exposes separate Consumer Control (volume, home) and
    # System Control (power) interfaces alongside its base keyboard node --
    # and all of them need to be read for every button to work. Device node
    # numbers aren't stable across reboots, so this filters by capability
    # rather than hardcoding paths.
    # SPLITTER screen N (2026-11-28): STRINGS_INPUT names the one relay
    # keyboard that screen's STRINGS types into. Read only that one, and
    # grab it so the app on the other screen never sees those keys.
    only = os.environ.get("STRINGS_INPUT")
    devices = []
    for path in evdev.list_devices():
        dev = evdev.InputDevice(path)
        if only:
            if dev.name == only:
                try:
                    dev.grab()
                except OSError:
                    pass
                devices.append(dev)
            continue
        if dev.capabilities().get(ecodes.EV_KEY):
            devices.append(dev)
    if not devices:
        # Puppets in the McBrain fleet run unattended, with no keyboard/
        # remote physically attached -- STRINGS launches this app
        # headless. An empty device list here just means the evdev
        # selector loop below never has anything to read, so the app
        # runs its normal render loop forever with no input reactivity,
        # rather than refusing to start. Production/dev use with a real
        # remote attached is unaffected.
        print("No keyboard input device found -- running headless/unattended.", file=sys.stderr)
    return devices


class FrameBuffer:
    """Direct writer for /dev/fb0, bypassing DRM page-flips entirely.

    Geometry is read from sysfs at open time since it depends on
    whichever output (composite/HDMI) is currently active.
    """

    def __init__(self, dev="/dev/fb0"):
        # SPLITTER (2026-11-28): on a Pi 5's second HDMI port the app draws
        # into SPLITTER's shared-memory screen instead of fb0; the JSON
        # SPLITTER_SCREEN points at gives its path and geometry.
        split = os.environ.get("SPLITTER_SCREEN")
        if split:
            meta = json.loads(Path(split).read_text())
            dev = meta["path"]
            self.width, self.height = meta["width"], meta["height"]
            self.bpp, self.stride = meta["bpp"], meta["stride"]
        else:
            sys_dir = Path("/sys/class/graphics") / Path(dev).name
            self.width, self.height = (int(x) for x in (sys_dir / "virtual_size").read_text().split(","))
            self.bpp = int((sys_dir / "bits_per_pixel").read_text())
            self.stride = int((sys_dir / "stride").read_text())
        self.bypp = self.bpp // 8
        self.row_bytes = self.width * self.bypp
        size = self.stride * self.height
        self.fd = os.open(dev, os.O_RDWR)
        self.mm = mmap.mmap(self.fd, size, mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ)
        if self.bpp not in (16, 32):
            raise RuntimeError(f"Unsupported framebuffer depth: {self.bpp}bpp")
        self.wide = self.width / self.height >= WIDE_ASPECT
        self._full = None  # black full-screen surface for pillar/letterboxing

    def content_size(self, surface):
        """Size to scale `surface` to so it keeps its own aspect on this
        screen: full screen when the aspects match, otherwise narrower
        (pillarbox) or shorter (letterbox), centered on black."""
        screen = display_aspect(self.width, self.height)
        content = display_aspect(*surface.get_size())
        if content < screen:
            return round(self.width * content / screen), self.height
        if content > screen:
            return self.width, round(self.height * screen / content)
        return self.width, self.height

    def write_surface(self, surface):
        size = self.content_size(surface)
        if surface.get_size() != size:
            surface = pygame.transform.scale(surface, size)
        if size != (self.width, self.height):
            if self._full is None:
                self._full = pygame.Surface((self.width, self.height))
            self._full.fill(BLACK)
            self._full.blit(surface, ((self.width - size[0]) // 2, (self.height - size[1]) // 2))
            surface = self._full
        arr = pygame.surfarray.pixels3d(surface).transpose(1, 0, 2)  # (H, W, RGB) uint8
        if self.bpp == 16:
            r = arr[:, :, 0].astype(np.uint16) >> 3
            g = arr[:, :, 1].astype(np.uint16) >> 2
            b = arr[:, :, 2].astype(np.uint16) >> 3
            raw = ((r << 11) | (g << 5) | b).astype("<u2").tobytes()
        else:
            alpha = np.zeros((self.height, self.width, 1), dtype=np.uint8)
            raw = np.concatenate([arr[:, :, ::-1], alpha], axis=2).astype(np.uint8).tobytes()

        if self.stride == self.row_bytes:
            self.mm.seek(0)
            self.mm.write(raw)
        else:
            for y in range(self.height):
                self.mm.seek(y * self.stride)
                self.mm.write(raw[y * self.row_bytes : (y + 1) * self.row_bytes])

    def close(self):
        self.mm.close()
        os.close(self.fd)


def show_splash(fb):
    """Blocking splash shown once at launch, before the app's real
    content appears -- purely cosmetic, so any failure (no splash.png
    deployed yet, bad image) just skips straight to normal startup
    instead of taking the whole app down over it. Scaled to fit within
    the frame preserving aspect ratio (not stretched to fill) and
    centered on black, since the source images aren't necessarily
    FRAME_W x FRAME_H's exact 3:2 ratio."""
    if not SPLASH_PATH.exists():
        return
    try:
        img = pygame.image.load(str(SPLASH_PATH)).convert()
    except (pygame.error, OSError) as exc:
        print(f"Splash load failed: {exc}", file=sys.stderr)
        return
    canvas = pygame.Surface((FRAME_W, FRAME_H))
    canvas.fill(BLACK)
    img_w, img_h = img.get_size()
    scale = min(FRAME_W / img_w, FRAME_H / img_h)
    scaled = pygame.transform.smoothscale(img, (int(img_w * scale), int(img_h * scale)))
    canvas.blit(scaled, ((FRAME_W - scaled.get_width()) // 2, (FRAME_H - scaled.get_height()) // 2))
    fb.write_surface(canvas)
    time.sleep(SPLASH_SECONDS)


# ABOUT screen (2026-09-22, fleet-wide -- same layout in every app except
# WX, duplicated per this codebase's no-shared-library convention). BACK
# toggles it from the app's home level. Title top center, settings in the
# middle, METAL SHOP logo bottom center. The logo is square-pixel art, so
# it's stretched horizontally by 720/640 to look right on the CRT's
# narrower-than-square 720x480 pixels.
ABOUT_MARGIN_Y = 48  # keeps title/logo inside the CRT's visible area
ABOUT_LINE_GAP = 8
ABOUT_COLUMN_GAP = 16
LOGO_X_STRETCH = 720 / 640


def load_about_logo(hd=False, scale=1.0):
    """HD's pixels are square, so there the logo only scales up with
    the canvas -- no 720/640 stretch."""
    try:
        img = pygame.image.load(str(LOGO_PATH)).convert_alpha()
    except (pygame.error, OSError) as exc:
        print(f"Logo load failed: {exc}", file=sys.stderr)
        return None
    w, h = img.get_size()
    x_stretch = 1.0 if hd else LOGO_X_STRETCH
    return pygame.transform.smoothscale(img, (round(w * x_stretch * scale), round(h * scale)))


def draw_about_screen(canvas, title_font, body_font, logo, title, rows, scale=1.0):
    """`rows` is a list of (label, value) -- labels right-aligned in an
    orange column, values left-aligned in white beside them, the block
    centered in the space between the title and the logo. A row with an
    empty label continues the previous row's value column. `scale`
    multiplies the margins and gaps (fonts and logo arrive pre-scaled)."""
    frame_w, frame_h = canvas.get_size()
    margin_y = round(ABOUT_MARGIN_Y * scale)
    canvas.fill(BLACK)
    title_surf = title_font.render(title, True, ORANGE)
    canvas.blit(title_surf, ((frame_w - title_surf.get_width()) // 2, margin_y))
    top = margin_y + title_surf.get_height()
    bottom = frame_h - margin_y
    if logo is not None:
        bottom -= logo.get_height()
        canvas.blit(logo, ((frame_w - logo.get_width()) // 2, bottom))
    if not rows:
        return
    label_surfs = [body_font.render(label, True, ORANGE) if label else None for label, _ in rows]
    value_surfs = [body_font.render(str(value), True, WHITE) for _, value in rows]
    label_w = max((l.get_width() for l in label_surfs if l), default=0)
    value_w = max(v.get_width() for v in value_surfs)
    line_h = body_font.get_linesize() + round(ABOUT_LINE_GAP * scale)
    col_gap = round(ABOUT_COLUMN_GAP * scale)
    x0 = (frame_w - (label_w + col_gap + value_w)) // 2
    y = top + (bottom - top - line_h * len(rows)) // 2
    for label_surf, value_surf in zip(label_surfs, value_surfs):
        if label_surf:
            canvas.blit(label_surf, (x0 + label_w - label_surf.get_width(), y))
        canvas.blit(value_surf, (x0 + label_w + col_gap, y))
        y += line_h


def make_tone_sound():
    n_samples = TONE_SAMPLE_RATE  # exactly 1 second -> loops with no click at 1kHz
    buf = array.array("h")
    for i in range(n_samples):
        sample = int(TONE_AMPLITUDE * math.sin(2 * math.pi * TONE_HZ * i / TONE_SAMPLE_RATE))
        buf.append(sample)
        buf.append(sample)  # stereo
    return pygame.mixer.Sound(buffer=buf.tobytes())


class BarsApp:
    def __init__(self):
        # pygame/SDL installs its own SIGINT/SIGTERM handler that turns the
        # signal into an SDL_QUIT event; since input is read via evdev and
        # nothing drains pygame's event queue, that would silently swallow
        # both signals. Install plain handlers so the process still
        # terminates normally.
        self._quit_requested = False
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        pygame.init()
        self.fb = FrameBuffer()
        # HD when settings.ini asks for it (or `auto` on a 16:9 screen) and
        # there are HD patterns to show; SD otherwise.
        self.display_setting = get_display_setting()
        hd_paths = load_pattern_paths(hd=True)
        want_hd = self.display_setting == "hd" or (self.display_setting == "auto" and self.fb.wide)
        self.hd = want_hd and bool(hd_paths)
        self.frame_w, self.frame_h = (HD_FRAME_W, HD_FRAME_H) if self.hd else (FRAME_W, FRAME_H)
        self.ui_scale = self.frame_h / FRAME_H  # fonts, padding and margins grow with the canvas
        pygame.display.set_mode((self.frame_w, self.frame_h))  # headless (dummy driver); needed for .convert()

        try:
            pygame.mixer.init(frequency=TONE_SAMPLE_RATE, size=-16, channels=2)
            self.audio_ok = True
        except pygame.error as exc:
            print(f"Audio init failed, tone disabled: {exc}", file=sys.stderr)
            self.audio_ok = False

        self.kbd_devices = find_keyboard_devices()
        self.selector = selectors.DefaultSelector()
        for dev in self.kbd_devices:
            self.selector.register(dev, selectors.EVENT_READ)
        self._known_paths = set(evdev.list_devices())

        self.pattern_paths = hd_paths if self.hd else load_pattern_paths()
        # Always start on whichever pattern sorts first by the patterns
        # folder's own BARS_NNNN_ numbering (SMPTE bars) -- pattern choice
        # is a runtime-only setting, not persisted across launches.
        self.index = 0
        self.image_cache = {}

        s = self.ui_scale
        self.dialog_font = pygame.font.Font(str(FONT_PATH), round(32 * s))
        self.osd_font = pygame.font.Font(str(FONT_PATH), round(36 * s))
        self.about_body_font = pygame.font.Font(str(FONT_PATH), round(26 * s))
        self.about_logo = load_about_logo(self.hd, s)
        self.about_active = False

        self.overlay = None  # None, "ip", "hostname", or "custom"
        self.tone_playing = False
        self.tone_sound = None
        self.power_dialog_active = False
        self.power_dialog_selection = 0  # index into POWER_OPTIONS, defaults to NO
        self.pending_power_action = None  # None, "shutdown", or "restart"
        self.pending_exit_code = 0  # 0 or EXIT_GOTO_HOME
        self._rel_accum = {"x": 0, "y": 0}
        self._abs_zone = {"x": 0, "y": 0}  # -1/0/1, last reported ABS_X/ABS_Y deflection zone

        # Tell the console driver to stop drawing its own cursor/text over
        # our framebuffer writes. Only possible on a real VT (not over SSH,
        # and not without any controlling terminal at all), set last since
        # it must be paired with the KD_TEXT restore in run()'s finally
        # block. Restored there.
        self.tty_fd = None
        self.console_graphics_mode = False
        try:
            self.tty_fd = os.open("/dev/tty", os.O_RDWR)
            fcntl.ioctl(self.tty_fd, KDSETMODE, KD_GRAPHICS)
            self.console_graphics_mode = True
        except OSError as exc:
            print(f"Console graphics mode not available: {exc}", file=sys.stderr)

        show_splash(self.fb)

    def _handle_signal(self, signum, frame):
        self._quit_requested = True

    def current_image(self):
        path = self.pattern_paths[self.index]
        img = self.image_cache.get(path)
        if img is None:
            img = pygame.image.load(str(path)).convert()
            self.image_cache[path] = img
        return img

    def build_pattern_canvas(self):
        canvas = pygame.Surface((self.frame_w, self.frame_h))
        img = self.current_image()
        if img.get_size() != canvas.get_size():  # a pattern drawn at some other size
            img = pygame.transform.smoothscale(img, canvas.get_size())
        canvas.blit(img, (0, 0))
        return canvas

    def px(self, value):
        """An SD (480-line) pixel measurement, scaled to this canvas."""
        return round(value * self.ui_scale)

    def draw_osd_box(self, canvas, text):
        text_surf = self.osd_font.render(text, True, WHITE)
        pad_x, pad_y = self.px(20), self.px(12)
        box = pygame.Surface((text_surf.get_width() + pad_x * 2, text_surf.get_height() + pad_y * 2))
        box.fill(BLACK)
        box.blit(text_surf, (pad_x, pad_y))
        canvas.blit(box, ((self.frame_w - box.get_width()) // 2, (self.frame_h - box.get_height()) // 2))

    def render(self):
        if self.about_active:
            canvas = pygame.Surface((self.frame_w, self.frame_h))
            display = f"HD {self.frame_w}X{self.frame_h}" if self.hd else "SD"
            draw_about_screen(canvas, self.osd_font, self.about_body_font, self.about_logo,
                              f"BARS ULRICH {VERSION}", [
                                  ("CUSTOM TEXT", get_custom_text()),
                                  ("PATTERNS", len(self.pattern_paths)),
                                  ("DISPLAY", display),
                              ], scale=self.ui_scale)
            if self.power_dialog_active:
                self.draw_power_dialog(canvas)
            self.fb.write_surface(canvas)
            return
        canvas = self.build_pattern_canvas()
        if self.overlay == "ip":
            self.draw_osd_box(canvas, get_ip_address())
        elif self.overlay == "hostname":
            self.draw_osd_box(canvas, get_hostname())
        elif self.overlay == "custom":
            self.draw_osd_box(canvas, get_custom_text())

        if self.power_dialog_active:
            self.draw_power_dialog(canvas)

        self.fb.write_surface(canvas)

    def draw_power_dialog(self, canvas):
        lines = ["ARE YOU SURE YOU WANT", "TO SHUT DOWN?"]
        line_surfs = [self.osd_font.render(line, True, WHITE) for line in lines]
        option_font = self.dialog_font
        option_surfs = [
            option_font.render(opt, True, BLACK if i == self.power_dialog_selection else ORANGE)
            for i, opt in enumerate(POWER_OPTIONS)
        ]

        px = self.px
        pad_x, pad_y, gap = px(40), px(24), px(40)
        options_w = sum(s.get_width() for s in option_surfs) + gap * (len(option_surfs) - 1)
        content_w = max(max(s.get_width() for s in line_surfs), options_w)
        content_h = (sum(s.get_height() for s in line_surfs) + px(10) * (len(line_surfs) - 1)
                     + px(30) + option_surfs[0].get_height())

        box = pygame.Surface((content_w + pad_x * 2, content_h + pad_y * 2))
        box.fill(BLACK)
        pygame.draw.rect(box, ORANGE, box.get_rect(), px(3))

        y = pad_y
        for surf in line_surfs:
            box.blit(surf, ((box.get_width() - surf.get_width()) // 2, y))
            y += surf.get_height() + px(10)
        y += px(20)

        x = (box.get_width() - options_w) // 2
        for i, surf in enumerate(option_surfs):
            if i == self.power_dialog_selection:
                highlight = pygame.Rect(x - px(10), y - px(6), surf.get_width() + px(20), surf.get_height() + px(12))
                pygame.draw.rect(box, ORANGE, highlight)
            box.blit(surf, (x, y))
            x += surf.get_width() + gap

        canvas.blit(box, ((canvas.get_width() - box.get_width()) // 2, (canvas.get_height() - box.get_height()) // 2))

    def set_tone(self, on):
        if not self.audio_ok or on == self.tone_playing:
            return
        if on:
            if self.tone_sound is None:
                self.tone_sound = make_tone_sound()
            self.tone_sound.play(loops=-1)
            self.tone_playing = True
        else:
            self.tone_sound.stop()
            self.tone_playing = False

    def toggle_tone(self):
        self.set_tone(not self.tone_playing)

    def next_pattern(self, step):
        self.index = (self.index + step) % len(self.pattern_paths)

    def cycle_overlay(self, step):
        self.overlay = OVERLAY_CYCLE[(OVERLAY_CYCLE.index(self.overlay) + step) % len(OVERLAY_CYCLE)]

    def handle_keycode(self, code):
        """Returns True if the app should redraw after this key."""
        # KEY_HOME/KEY_HOMEPAGE/KEY_BACK/KEY_COMPOSE/KEY_POWER/KEY_VOLUME{UP,DOWN}/KEY_F2/KEY_F3
        # below are the remote control's Home/Back/Menu/Power/Volume buttons (or their keyboard
        # equivalents) -- see the evdev capture in the README for how those were identified.
        # Home is distinct from Back/Menu/Q/Esc: it exits with EXIT_GOTO_HOME
        # to jump straight to Health Monitor, skipping the App Menu --
        # Menu/Q/Esc exit normally, which just returns to the App Menu
        # (their immediate parent). See menu.py's launch_app() for the
        # sentinel check. Back toggles the ABOUT screen instead of
        # quitting (2026-09-22) -- under STRINGS, quitting just meant an
        # unwanted restart. While ABOUT is up, only Back/Home/Power/Q/Esc
        # /Menu do anything, so nothing changes unseen behind it.
        if self.power_dialog_active:
            return self.handle_power_dialog_keycode(code)
        if code in (ecodes.KEY_HOMEPAGE, ecodes.KEY_HOME):
            return "quit_home"
        elif code in (ecodes.KEY_Q, ecodes.KEY_ESC, ecodes.KEY_COMPOSE):
            return "quit"
        elif code == ecodes.KEY_BACK:
            self.about_active = not self.about_active
        elif code == ecodes.KEY_POWER:
            self.power_dialog_active = True
            self.power_dialog_selection = 0
        elif self.about_active:
            return False
        elif code == ecodes.KEY_LEFT:
            self.next_pattern(-1)
        elif code == ecodes.KEY_RIGHT:
            self.next_pattern(1)
        elif code == ecodes.KEY_UP:
            self.cycle_overlay(1)
        elif code == ecodes.KEY_DOWN:
            self.cycle_overlay(-1)
        elif code == ecodes.KEY_I:
            self.overlay = None if self.overlay == "ip" else "ip"
        elif code == ecodes.KEY_H:
            self.overlay = None if self.overlay == "hostname" else "hostname"
        elif code == ecodes.KEY_C:
            self.overlay = None if self.overlay == "custom" else "custom"
        elif code == ecodes.KEY_T:
            self.toggle_tone()
            return False
        elif code in (ecodes.KEY_VOLUMEDOWN, ecodes.KEY_F3):
            self.set_tone(False)
            return False
        elif code in (ecodes.KEY_VOLUMEUP, ecodes.KEY_F2):
            self.set_tone(True)
            return False
        else:
            return False
        return True

    def handle_power_dialog_keycode(self, code):
        """Returns True if the app should redraw after this key."""
        if code in (ecodes.KEY_LEFT, ecodes.KEY_UP):
            self.power_dialog_selection = (self.power_dialog_selection - 1) % len(POWER_OPTIONS)
        elif code in (ecodes.KEY_RIGHT, ecodes.KEY_DOWN):
            self.power_dialog_selection = (self.power_dialog_selection + 1) % len(POWER_OPTIONS)
        elif code in (ecodes.KEY_ENTER, ecodes.KEY_KPENTER, ecodes.BTN_LEFT, ecodes.BTN_MOUSE):
            choice = POWER_OPTIONS[self.power_dialog_selection]
            if choice == "NO":
                self.power_dialog_active = False
            else:
                return "shutdown" if choice == "YES" else "restart"
        elif code in (ecodes.KEY_ESC, ecodes.KEY_BACK, ecodes.KEY_POWER):
            self.power_dialog_active = False
        else:
            return False
        return True

    def handle_rel_event(self, code, value):
        """Translates the remote's air-mouse-mode movement into the same
        discrete direction presses its keyboard-mode D-pad sends, so
        navigation works no matter which mode the remote happens to be in."""
        if code == ecodes.REL_X:
            axis = "x"
        elif code == ecodes.REL_Y:
            axis = "y"
        else:
            return False
        self._rel_accum[axis] += value
        accum = self._rel_accum[axis]
        if abs(accum) < MOUSE_MOVE_THRESHOLD:
            return False
        self._rel_accum[axis] = 0
        if axis == "x":
            synthetic = ecodes.KEY_RIGHT if accum > 0 else ecodes.KEY_LEFT
        else:
            synthetic = ecodes.KEY_DOWN if accum > 0 else ecodes.KEY_UP
        return self.handle_keycode(synthetic)

    def handle_abs_event(self, code, value):
        """Cheap USB gamepad D-pad support -- its Left/Right/Up/Down report as
        ABS_X/ABS_Y jumping straight from center (127) to a rail (0 or 255),
        not as KEY_LEFT/etc or REL motion. Edge-triggered on entering a
        deflected zone so a press fires one direction change, same as a real
        keypress, rather than repeat-firing every event while held at the rail."""
        if code == ecodes.ABS_X:
            axis = "x"
        elif code == ecodes.ABS_Y:
            axis = "y"
        else:
            return False
        if value < ABS_CENTER - ABS_DEADZONE:
            zone = -1
        elif value > ABS_CENTER + ABS_DEADZONE:
            zone = 1
        else:
            zone = 0
        prev_zone = self._abs_zone[axis]
        self._abs_zone[axis] = zone
        if zone == 0 or zone == prev_zone:
            return False
        if axis == "x":
            synthetic = ecodes.KEY_RIGHT if zone > 0 else ecodes.KEY_LEFT
        else:
            synthetic = ecodes.KEY_DOWN if zone > 0 else ecodes.KEY_UP
        return self.handle_keycode(synthetic)

    def _drop_device(self, device):
        try:
            self.selector.unregister(device)
        except (KeyError, ValueError):
            pass
        if device in self.kbd_devices:
            self.kbd_devices.remove(device)
        try:
            device.close()
        except OSError:
            pass

    def _refresh_devices(self):
        """Hotplug: input devices that appeared since the last check (a
        keyboard switched back on, a BT reconnect, a remote dongle plugged
        in) join the selector without restarting the app, so the current
        pattern is kept."""
        paths = set(evdev.list_devices())
        new = paths - self._known_paths
        self._known_paths = paths
        if not new:
            return
        open_paths = {d.path for d in self.kbd_devices}
        for dev in find_keyboard_devices():
            if dev.path in new and dev.path not in open_paths:
                self.kbd_devices.append(dev)
                self.selector.register(dev, selectors.EVENT_READ)
            else:
                dev.close()

    def run(self):
        try:
            self.render()
            running = True
            while running and not self._quit_requested:
                ready = self.selector.select(timeout=1) if self.kbd_devices else (time.sleep(1) or [])
                if not ready:
                    self._refresh_devices()
                for key, _ in ready:
                    device = key.fileobj
                    try:
                        events = list(device.read())
                    except OSError:
                        # Keyboard switched off / BT link dropped: forget it
                        # and keep running. _refresh_devices() picks it back
                        # up when it reappears.
                        self._drop_device(device)
                        continue
                    for event in events:
                        if event.type == ecodes.EV_KEY and event.value == 1:  # 1 == key down (skip up/repeat)
                            result = self.handle_keycode(event.code)
                        elif event.type == ecodes.EV_REL:
                            result = self.handle_rel_event(event.code, event.value)
                        elif event.type == ecodes.EV_ABS:
                            result = self.handle_abs_event(event.code, event.value)
                        else:
                            continue
                        if result == "quit":
                            running = False
                        elif result == "quit_home":
                            running = False
                            self.pending_exit_code = EXIT_GOTO_HOME
                        elif result in ("shutdown", "restart"):
                            self.pending_power_action = result
                            running = False
                        elif result:
                            self.render()
                    if not running:
                        break
        finally:
            if self.tone_playing:
                self.tone_sound.stop()
            self.fb.close()
            if self.console_graphics_mode:
                fcntl.ioctl(self.tty_fd, KDSETMODE, KD_TEXT)
                os.write(self.tty_fd, b"\033[2J\033[H")  # clear screen, home cursor
            if self.tty_fd is not None:
                os.close(self.tty_fd)
            pygame.quit()

        if self.pending_power_action == "shutdown":
            subprocess.run(["sudo", "shutdown", "-h", "now"])
        elif self.pending_power_action == "restart":
            subprocess.run(["sudo", "shutdown", "-r", "now"])

        sys.exit(self.pending_exit_code)


def main():
    BarsApp().run()


if __name__ == "__main__":
    main()
