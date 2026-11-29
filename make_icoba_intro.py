import math, random, subprocess, sys, wave
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

SRC, OUT = sys.argv[1], sys.argv[2]
W, H, FPS, DUR = 1920, 1080, 30, 10.0
N = int(FPS * DUR)
random.seed(7)

src = Image.open(SRC).convert("RGB")

# ---------- assets ----------
def dark_to_alpha(img):
    a = np.asarray(img).astype(np.float32)
    lum = a.mean(2)
    alpha = np.clip((238 - lum) / (238 - 70), 0, 1)
    rgba = np.zeros(a.shape[:2] + (4,), np.uint8)
    rgba[..., :3] = (35, 24, 21)
    rgba[..., 3] = (alpha * 255).astype(np.uint8)
    return Image.fromarray(rgba, "RGBA")

LS = 1.45
word = dark_to_alpha(src.crop((645, 40, 1360, 312)))
key = dark_to_alpha(src.crop((1370, 40, 1570, 312)))
word = word.resize((int(word.width * LS), int(word.height * LS)), Image.LANCZOS)
key = key.resize((int(key.width * LS), int(key.height * LS)), Image.LANCZOS)
total_w = word.width + int(10 * LS) + key.width
LX = (W - total_w) // 2
LY = 150
WORD_POS = (LX, LY)
KEY_POS = (LX + word.width + int(10 * LS), LY)

GS = 2400 / 1942
gsrc = src.copy()
ImageDraw.Draw(gsrc).rectangle((640, 0, 1570, 308), fill=(255, 255, 255))
gems = gsrc.crop((27, 300, 1969, 576))
gems = gems.resize((2400, int(gems.height * GS)), Image.LANCZOS)
GH = gems.height
GY = H - GH
NSL = 16
slw = gems.width // NSL
slices = [gems.crop((i * slw, 0, (i + 1) * slw if i < NSL - 1 else gems.width, GH)) for i in range(NSL)]

def star(size, color):
    s = size * 4
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c = s / 2
    for ang, ln, wd in ((0, 0.5, 0.06), (90, 0.5, 0.06), (45, 0.28, 0.04), (135, 0.28, 0.04)):
        a = math.radians(ang)
        pts = []
        for t, r in ((0, ln), (90, wd), (180, ln), (270, wd)):
            b = a + math.radians(t)
            pts.append((c + math.cos(b) * r * s, c + math.sin(b) * r * s))
        d.polygon(pts, fill=color)
    glow = im.filter(ImageFilter.GaussianBlur(s * 0.06))
    im = Image.alpha_composite(glow, im)
    return im.resize((size, size), Image.LANCZOS)

STAR_W = star(90, (255, 255, 255, 255))
STAR_G = star(90, (214, 172, 70, 255))

sparkles = []
for _ in range(22):  # over gems
    sparkles.append(dict(x=random.uniform(40, W - 40), y=random.uniform(GY + 40, H - 30),
                         t0=random.uniform(1.2, 9.0), dur=random.uniform(0.6, 1.1),
                         sz=random.uniform(0.35, 0.8), img=STAR_W))
for _ in range(9):  # around logo
    sparkles.append(dict(x=random.uniform(LX - 40, LX + total_w + 40),
                         y=random.choice([random.uniform(LY - 30, LY + 30), random.uniform(LY + 330, LY + 400)]),
                         t0=random.uniform(2.2, 8.8), dur=random.uniform(0.7, 1.2),
                         sz=random.uniform(0.3, 0.6), img=STAR_G))

fpath = "/usr/share/fonts/truetype/inter/Inter-Light.ttf"
try:
    font = ImageFont.truetype(fpath, 40)
except OSError:
    font = ImageFont.truetype(subprocess.check_output(["fc-match", "-f", "%{file}", "Inter:light"]).decode(), 40)

def spaced_text(text, font, spacing, color):
    widths = [font.getlength(ch) for ch in text]
    tw = int(sum(widths) + spacing * (len(text) - 1)) + 4
    im = Image.new("RGBA", (tw, 70), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    x = 0
    for ch, w in zip(text, widths):
        d.text((x, 8), ch, font=font, fill=color)
        x += w + spacing
    return im

TAG = spaced_text("icoba.official.ec", font, 10, (110, 100, 96, 255))
TAGY = LY + word.height + 40

# ---------- easing ----------
def clamp(x, a=0.0, b=1.0): return max(a, min(b, x))
def prog(t, t0, d): return clamp((t - t0) / d)
def ease_out_cubic(x): return 1 - (1 - x) ** 3
def ease_out_back(x, s=1.6):
    x -= 1
    return x * x * ((s + 1) * x + s) + 1
def ease_in_out(x): return 0.5 - 0.5 * math.cos(math.pi * x)

def with_alpha(im, a):
    if a >= 0.999: return im
    r, g, b, al = im.split()
    al = al.point(lambda v: int(v * a))
    return Image.merge("RGBA", (r, g, b, al))

# shine band for the word
word_alpha = np.asarray(word.split()[3]).astype(np.float32) / 255
yy, xx = np.mgrid[0:word.height, 0:word.width]
gold = np.zeros((word.height, word.width, 4), np.uint8)
gold[..., 0], gold[..., 1], gold[..., 2] = 236, 200, 110

def shine_layer(p):
    cx = -300 + p * (word.width + 600)
    d = (xx + yy * 0.45) - cx
    band = np.exp(-(d / 70) ** 2)
    g = gold.copy()
    g[..., 3] = (band * word_alpha * 220).astype(np.uint8)
    return Image.fromarray(g, "RGBA")

# ---------- render ----------
ff = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                       "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "slow",
                       "-crf", "16", "-pix_fmt", "yuv420p", OUT + ".video.mp4"], stdin=subprocess.PIPE)

for f in range(N):
    t = f / FPS
    fr = Image.new("RGBA", (W, H), (255, 255, 255, 255))

    # gems: staggered rise + slow pan
    pan = -ease_in_out(t / DUR) * (gems.width - W)
    for i, sl in enumerate(slices):
        p = prog(t, 0.15 + abs(i - NSL / 2) * 0.05, 0.9)
        if p <= 0: continue
        y = GY + (1 - ease_out_back(p, 1.2)) * (GH + 60)
        fr.alpha_composite(sl.convert("RGBA"), (int(round(pan + i * slw)), int(round(y))))

    # word: pop in
    p = prog(t, 1.0, 0.9)
    if p > 0:
        s = 0.82 + 0.18 * ease_out_back(p, 1.4)
        wim = word
        if t >= 3.3 and t <= 4.5:
            wim = word.copy()
            wim.alpha_composite(shine_layer(prog(t, 3.3, 1.2)))
        wim = with_alpha(wim, ease_out_cubic(clamp(p * 1.6)))
        if abs(s - 1) > 1e-3:
            wim = wim.resize((max(1, int(word.width * s)), max(1, int(word.height * s))), Image.BICUBIC)
        cx, cy = WORD_POS[0] + word.width / 2, WORD_POS[1] + word.height / 2
        fr.alpha_composite(wim, (int(cx - wim.width / 2), int(cy - wim.height / 2)))

    # key: drop in and swing from the top hexagon
    p = prog(t, 1.7, 0.5)
    if p > 0:
        tt = t - 1.7
        ang = 22 * math.exp(-tt * 1.6) * math.cos(tt * 6.5)
        pivot = (key.width * 0.55, key.height * 0.25)
        kim = with_alpha(key, ease_out_cubic(p))
        canvas = Image.new("RGBA", (key.width * 2, key.height * 2), (0, 0, 0, 0))
        off = (int(key.width - pivot[0]), int(key.height - pivot[1]))
        canvas.alpha_composite(kim, off)
        canvas = canvas.rotate(ang, resample=Image.BICUBIC, center=(key.width, key.height))
        dy = -40 * (1 - ease_out_cubic(p))
        fr.alpha_composite(canvas, (int(KEY_POS[0] + pivot[0] - key.width), int(KEY_POS[1] + pivot[1] - key.height + dy)))

    # tagline
    p = prog(t, 4.3, 1.0)
    if p > 0:
        e = ease_out_cubic(p)
        fr.alpha_composite(with_alpha(TAG, e), ((W - TAG.width) // 2, int(TAGY + 20 * (1 - e))))
        lw = int(220 * e)
        d = ImageDraw.Draw(fr)
        ly = TAGY + 82
        d.line([(W // 2 - lw, ly), (W // 2 + lw, ly)], fill=(200, 170, 100, 255), width=2)

    # sparkles
    for sp in sparkles:
        p = (t - sp["t0"]) / sp["dur"]
        if 0 < p < 1:
            k = math.sin(math.pi * p)
            size = max(2, int(sp["img"].width * sp["sz"] * k))
            im = sp["img"].resize((size, size), Image.BICUBIC).rotate(p * 60, resample=Image.BICUBIC)
            gx = sp["x"] + (pan if sp["img"] is STAR_W else 0)
            fr.alpha_composite(im, (int(gx - size / 2), int(sp["y"] - size / 2)))

    # gentle zoom + fade in/out
    z = 1.0 + 0.035 * (t / DUR)
    out = fr.convert("RGB")
    if z > 1.0005:
        cw, ch = W / z, H / z
        out = out.resize((W, H), Image.BICUBIC, box=((W - cw) / 2, (H - ch) / 2, (W + cw) / 2, (H + ch) / 2))
    fade = prog(t, DUR - 0.7, 0.7)
    if fade > 0:
        out = Image.blend(out, Image.new("RGB", (W, H), (255, 255, 255)), ease_in_out(fade))
    ff.stdin.write(out.tobytes())

ff.stdin.close()
ff.wait()

# ---------- audio ----------
SR = 48000
n = int(SR * DUR)
audio = np.zeros(n)
tt = np.arange(n) / SR

def bell(t0, freq, amp, decay=1.8):
    i0 = int(t0 * SR)
    L = n - i0
    x = np.arange(L) / SR
    env = np.exp(-x * decay) * (1 - np.exp(-x * 400))
    s = (np.sin(2 * np.pi * freq * x) + 0.35 * np.sin(2 * np.pi * freq * 2.76 * x) * np.exp(-x * 3)
         + 0.18 * np.sin(2 * np.pi * freq * 5.4 * x) * np.exp(-x * 6))
    audio[i0:] += amp * env * s

midi = lambda m: 440 * 2 ** ((m - 69) / 12)
pent = [72, 74, 76, 79, 81, 84, 86, 88]
for i in range(8):  # gems arriving
    bell(0.35 + i * 0.09, midi(pent[i]), 0.10, 3.0)
for m in (60, 64, 67, 72, 76):  # logo chord
    bell(1.05, midi(m), 0.13, 0.9)
bell(1.9, midi(91), 0.08, 2.5)  # key
for i, m in enumerate((84, 88, 91, 96)):  # shine
    bell(3.3 + i * 0.07, midi(m), 0.06, 2.2)
bell(4.35, midi(79), 0.07, 1.2)
# soft pad
pad_env = np.clip(tt / 1.5, 0, 1) * np.clip((DUR - tt) / 1.5, 0, 1)
for m in (48, 55, 60, 64):
    f = midi(m)
    audio += 0.03 * pad_env * (np.sin(2 * np.pi * f * tt) + 0.3 * np.sin(2 * np.pi * f * 2.003 * tt))
# simple reverb
rng = np.random.default_rng(1)
ir_len = int(SR * 1.6)
ir = rng.standard_normal(ir_len) * np.exp(-np.arange(ir_len) / SR * 3.5)
ir[0] = 0
wet = np.fft.irfft(np.fft.rfft(audio, 2 * n) * np.fft.rfft(ir, 2 * n))[:n]
audio = audio + 0.025 * wet
audio *= np.clip((DUR - tt) / 0.7, 0, 1)
audio = audio / np.max(np.abs(audio)) * 0.7
pcm = (np.stack([audio, audio], 1) * 32767).astype(np.int16)
with wave.open(OUT + ".wav", "wb") as wf:
    wf.setnchannels(2); wf.setsampwidth(2); wf.setframerate(SR); wf.writeframes(pcm.tobytes())

subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", OUT + ".video.mp4", "-i", OUT + ".wav",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", OUT], check=True)
print("done")
