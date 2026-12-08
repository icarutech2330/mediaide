import json
import math
import os
import random
import sys
import time

# Allow running from SSH on the Pi's display when needed:
#   DISPLAY=:0 python MediAide/face.py
if not os.environ.get("DISPLAY") and not os.environ.get("SDL_VIDEODRIVER"):
    # Try common defaults for Raspberry Pi desktop / framebuffer.
    if os.path.exists("/tmp/.X11-unix/X0"):
        os.environ["DISPLAY"] = ":0"
    else:
        os.environ.setdefault("SDL_FBDEV", "/dev/fb0")

import pygame

pygame.init()

# === Screen setup for 5" Pi touchscreen (800x480) ===
WIDTH, HEIGHT = 800, 480

def _create_screen():
    flags_full = pygame.NOFRAME | pygame.FULLSCREEN
    flags_window = 0
    # Allow override: FACE_WINDOW=1 python MediAide/face.py
    if os.environ.get("FACE_WINDOW") == "1":
        return pygame.display.set_mode((WIDTH, HEIGHT), flags_window)
    try:
        return pygame.display.set_mode((WIDTH, HEIGHT), flags_full)
    except Exception:
        pass
    try:
        return pygame.display.set_mode((WIDTH, HEIGHT), flags_window)
    except Exception:
        # Last resort: let SDL choose
        return pygame.display.set_mode((WIDTH, HEIGHT))

screen = _create_screen()
pygame.display.set_caption("MediAide Face")
clock = pygame.time.Clock()

def _font(size, bold=False):
    try:
        f = pygame.font.SysFont("arial", size, bold=bold)
        if f is not None:
            return f
    except Exception:
        pass
    return pygame.font.Font(None, size)

font_large = _font(34, bold=True)
font_medium = _font(28, bold=True)
font_small = _font(24)

# === Colors ===
WHITE = (255, 255, 255)
BLACK = (0, 0, 0)
PINK = (255, 182, 193)
RED = (255, 100, 100)
TONGUE = (255, 120, 150)
BLUE = (40, 120, 255)
GREEN = (40, 160, 90)
DARK = (30, 30, 30)

# === States ===
blink = False
look_dir = "center"
mood = "normal"  # normal, happy, laugh, surprised, sleepy
last_blink = time.time()
last_mood = time.time()
last_glance = time.time()
last_state_read = 0.0

# === Timings (seconds) ===
BLINK_INTERVAL = 3
BLINK_DURATION = 0.2
MOOD_INTERVAL = 6
GLANCE_INTERVAL = 4
GLANCE_DURATION = 1.5
STATE_POLL_INTERVAL = 0.5

STATE_FILE = os.path.join(os.path.dirname(__file__), "face_state.json")

state = {
    "message": "",
    "mood": "",
    "temp_c": None,
    "bpm": None,
    "spo2": None,
    "show_sensors": True,
}


def load_state():
    """Load shared state written by the web dashboard."""
    global state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            state.update(data)
    except FileNotFoundError:
        pass
    except Exception:
        # Ignore malformed/partial writes; next poll will retry.
        pass


def draw_text_center(text, y, font, color=BLACK, max_width=760):
    if not text:
        return
    # Simple word wrap
    words = str(text).split()
    lines = []
    line = ""
    for word in words:
        test = (line + " " + word).strip()
        if font.size(test)[0] <= max_width:
            line = test
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)

    for i, ln in enumerate(lines[:3]):
        surf = font.render(ln, True, color)
        rect = surf.get_rect(center=(WIDTH // 2, y + i * (font.get_height() + 4)))
        screen.blit(surf, rect)


def draw_face(blink, look_dir, mood):
    screen.fill(WHITE)
    cx, cy = WIDTH // 2, HEIGHT // 2

    # --- Adjust emotion parameters ---
    if mood == "normal":
        brow_offset = 0
        eye_size = 60
        mouth_type = "smile"
    elif mood == "happy":
        brow_offset = 5
        eye_size = 60
        mouth_type = "bigsmile"
    elif mood == "laugh":
        brow_offset = 8
        eye_size = 60
        mouth_type = "laugh"
    elif mood == "surprised":
        brow_offset = -10
        eye_size = 70
        mouth_type = "O"
    elif mood == "sleepy":
        brow_offset = 15
        eye_size = 30
        mouth_type = "smile"
    else:
        brow_offset = 0
        eye_size = 60
        mouth_type = "smile"

    # --- Eyebrows ---
    pygame.draw.arc(screen, BLACK, (cx - 180, 60 + brow_offset, 150, 70), math.pi * 1.1, math.pi * 1.9, 7)
    pygame.draw.arc(screen, BLACK, (cx + 30, 60 + brow_offset, 150, 70), math.pi * 1.2, math.pi * 2.0, 7)

    # --- Eye look direction ---
    shift = {"left": -12, "right": 12}.get(look_dir, 0)

    # --- Eyes ---
    if blink and mood != "sleepy":
        pygame.draw.line(screen, BLACK, (cx - 160, 180), (cx - 40, 180), 12)
        pygame.draw.line(screen, BLACK, (cx + 40, 180), (cx + 160, 180), 12)
    else:
        pygame.draw.circle(screen, BLACK, (cx - 100, 180), eye_size)
        pygame.draw.circle(screen, BLACK, (cx + 100, 180), eye_size)
        pygame.draw.circle(screen, WHITE, (cx - 80 + shift, 160), 15)
        pygame.draw.circle(screen, WHITE, (cx + 120 + shift, 160), 15)

    # --- Cheeks ---
    pygame.draw.circle(screen, PINK, (cx - 160, 280), 30)
    pygame.draw.circle(screen, PINK, (cx + 160, 280), 30)

    # --- Mouth variations ---
    if mouth_type == "smile":
        pygame.draw.arc(screen, RED, (cx - 90, 260, 180, 80), 3.6, 5.8, 7)
    elif mouth_type == "bigsmile":
        pygame.draw.arc(screen, RED, (cx - 100, 250, 200, 90), 3.6, 5.8, 9)
    elif mouth_type == "laugh":
        pygame.draw.ellipse(screen, RED, (cx - 80, 250, 160, 90))
        pygame.draw.ellipse(screen, BLACK, (cx - 75, 255, 150, 80))
        pygame.draw.ellipse(screen, TONGUE, (cx - 45, 280, 90, 35))
    elif mouth_type == "O":
        pygame.draw.circle(screen, RED, (cx, 300), 35, 6)

    # --- Sensor/status overlay ---
    draw_overlay()


def format_value(value, suffix=""):
    if value is None or value == "":
        return "--"
    try:
        if isinstance(value, float):
            if suffix == " bpm":
                return f"{value:.0f}{suffix}"
            return f"{value:.1f}{suffix}"
        return f"{value}{suffix}"
    except Exception:
        return str(value)


def draw_overlay():
    # Message bubble / instruction
    message = (state.get("message") or "").strip()
    if message:
        # Semi-opaque banner
        banner = pygame.Surface((WIDTH, 90), pygame.SRCALPHA)
        banner.fill((255, 255, 255, 220))
        screen.blit(banner, (0, 0))
        pygame.draw.rect(screen, BLUE, (10, 8, WIDTH - 20, 74), 3, border_radius=12)
        draw_text_center(message, 45, font_large, BLUE)

    # Sensor readout at bottom
    if state.get("show_sensors", True):
        temp_c = state.get("temp_c")
        bpm = state.get("bpm")
        spo2 = state.get("spo2")

        panel = pygame.Surface((WIDTH, 56), pygame.SRCALPHA)
        panel.fill((255, 255, 255, 230))
        screen.blit(panel, (0, HEIGHT - 56))
        pygame.draw.line(screen, (200, 200, 200), (0, HEIGHT - 56), (WIDTH, HEIGHT - 56), 2)

        temp_text = format_value(temp_c, " C")
        bpm_text = format_value(bpm, " bpm")
        spo2_text = format_value(spo2, " %")
        status = f"Temp: {temp_text}    HR: {bpm_text}    SpO2: {spo2_text}"
        draw_text_center(status, HEIGHT - 28, font_medium, DARK)


def main():
    global blink, look_dir, mood, last_blink, last_mood, last_glance, last_state_read

    print("[FACE] Starting face display...")
    print(f"[FACE] State file: {STATE_FILE}")
    print("[FACE] Press ESC to exit. Use FACE_WINDOW=1 for windowed mode.")

    running = True
    while running:
        t = time.time()

        # Poll shared state from web dashboard
        if t - last_state_read >= STATE_POLL_INTERVAL:
            load_state()
            last_state_read = t

        # External mood override from dashboard (optional)
        requested_mood = (state.get("mood") or "").strip().lower()
        active_mood = requested_mood if requested_mood in {"normal", "happy", "laugh", "surprised", "sleepy"} else mood

        # Blink
        if not blink and t - last_blink >= BLINK_INTERVAL:
            blink = True
            last_blink = t
        elif blink and t - last_blink >= BLINK_DURATION:
            blink = False
            last_blink = t

        # Mood cycle (only when no external mood override)
        if not requested_mood:
            if t - last_mood >= MOOD_INTERVAL:
                mood = random.choice(["normal", "happy", "laugh", "surprised", "sleepy"])
                last_mood = t
            active_mood = mood

        # Side glance
        if look_dir == "center" and t - last_glance >= GLANCE_INTERVAL:
            look_dir = random.choice(["left", "right"])
            last_glance = t
        elif look_dir != "center" and t - last_glance >= GLANCE_DURATION:
            look_dir = "center"
            last_glance = t

        draw_face(blink, look_dir, active_mood)

        for e in pygame.event.get():
            if e.type == pygame.QUIT:
                running = False
            elif e.type == pygame.KEYDOWN and e.key == pygame.K_ESCAPE:
                running = False
            elif e.type == pygame.MOUSEBUTTONDOWN:
                # touch = instant happy reaction (only when not overridden)
                if not requested_mood:
                    mood = "happy"
                    last_mood = t

        pygame.display.flip()
        clock.tick(30)

    pygame.quit()
    sys.exit()


if __name__ == "__main__":
    main()
