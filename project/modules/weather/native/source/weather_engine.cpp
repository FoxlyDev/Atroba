#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
// Control Center embedded Weather engine.
// Seasonal particles, accumulation, mouse interaction, holidays and GPU renderer are
// adapted from the user-supplied Weather 4.2 source. No standalone app/UI is started.
#define CONTROL_CENTER_EMBEDDED 1
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <windows.h>
#include <winhttp.h>
#include <shellapi.h>
#include <dwmapi.h>
#include <objbase.h>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <cwchar>
#include <cstdio>
#include <cstdarg>
#include <climits>
#include <string>
#include <vector>
#include <algorithm>
#include <mutex>
#include <memory>

#include "json.h"

// Подоконник — живой рабочий стол на все четыре сезона (раньше «Сугроб»).
// Прозрачное окно поверх всего: снежинки падают и копятся сугробами на окнах
// (с учётом скруглённых углов Windows 11) и на панели задач. Из снега можно
// лепить снежки и снеговиков, кидаться ими; по панели задач ездит бульдозер.

#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <shellapi.h>
#include <dwmapi.h>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <cwchar>
#include <cstdio>
#include <cstdarg>
#include <climits>
#include <vector>
#include <string>
#include <unordered_map>
#include <algorithm>
#include <mmsystem.h>
#include <commctrl.h>
#include <winhttp.h>

#ifndef DWMWA_CLOAKED
#define DWMWA_CLOAKED 14
#endif
#ifndef DWMWA_EXTENDED_FRAME_BOUNDS
#define DWMWA_EXTENDED_FRAME_BOUNDS 9
#endif
#define SUGROB_DWMWA_WINDOW_CORNER_PREFERENCE 33
#ifndef LLMHF_INJECTED
#define LLMHF_INJECTED 1
#endif

#define IDI_APP 1

// Настройки поступают только из Control Center через Weather_ApplyJson.
static int  gIntensityPct = 50;  // сила снегопада/листопада 0..100
static int  gWindPct   = 0;      // сила ветра 0..100 (0 — без постоянного ветра)
static int  gWindAngle = 0;      // направление ветра в градусах: 0 — вправо, 90 — вверх, 180 — влево, 270 — вниз
static float gWindYNow = 0;      // вертикальная составляющая ветра текущего кадра (экранный Y растёт вниз)
static int  gSeasonMode = 4;     // 0 зима, 1 весна, 2 лето, 3 осень, 4 — по календарю
static int  gSeason    = 0;      // текущий сезон
static volatile LONG gWeatherSeasonSnapshot = 0; // thread-safe snapshot exposed to the host
static int  gRainMode  = 1;      // дождь: 0 никогда, 1 иногда, 2 всегда
static bool gCrittersOn = false; // бабочки, птицы
// язык интерфейса: 0 — русский, 1 — английский
static int gLang = 0;
static const char* T8(const char* ru, const char* en) { return gLang == 1 ? en : ru; }
static const wchar_t* TW(const wchar_t* ru, const wchar_t* en) { return gLang == 1 ? en : ru; }
// Экономия ресурсов: режим от батареи и облегчённый режим отрисовки.
static int gBatteryMode = 0;
static bool gOnBattery = false;
static bool gLightMode = false;
// Погодные данные для сезонных эффектов.
static bool gWeatherOn = false;
static std::wstring gWeatherCity;
static double gLat = 0, gLon = 0;
static int  gFireflyMode = 0;    // светлячки летом: 0 нет, 1 вечером, 2 всегда
static bool gSnowOn    = true;   // эффекты включены
static bool gGrassOn   = true;   // трава и цветы весной/летом
static bool gCapsOn    = false;  // сугробы/листва/трава на окнах
static bool gCapsTaskbar = false; // то же на панели задач
static bool gHideFullscreen = true; // прятать эффекты в играх и видео на весь экран
static bool gHideMaximized = false; // прятать эффекты, пока активно развёрнутое окно
#ifdef SUGROB_PERFLOG
static bool gPerfHideSnow = false;  // тестовая сборка: снег спрятан на время замера
static ULONGLONG gPerfFrames = 0;   // тестовая сборка: сколько кадров снега нарисовано
#endif
static inline bool anyCaps() { return gCapsOn || gCapsTaskbar; }
static bool gMenOn     = false;  // снеговики сами появляются
static bool gInteract  = false;  // играть со снегом мышкой
static bool gDozerOn   = false;  // бульдозер на панели задач
static int  gDozerEvery = 0;     // как часто приезжает, секунд; 0 — когда накопится
static float gDozerTimer = 0;

// ---------------------------------------------------------------- глобальные
static HINSTANCE gInst;
static HWND gOverlay = nullptr, gMsgWnd = nullptr;
static HHOOK gMouseHook = nullptr;

static int gVX = 0, gVY = 0, gW = 0, gH = 0;   // виртуальный экран
static HDC gMemDC = nullptr;
static HBITMAP gDib = nullptr, gOldBmp = nullptr;
static uint32_t* gPix = nullptr;
static std::vector<RECT> gMons;
static float S = 1.0f;                          // масштаб DPI
static float gCornerR = 0;                      // радиус скругления окон (Win11)
static bool gDrewLast = false;
// грязные плитки 64×64: стираем и отправляем на экран только то, где что-то нарисовано
static const int kTileShift = 6;
static int gTW = 0, gTH = 0;
static std::vector<uint8_t> gTileNow, gTilePrev;
// где в плитке реально рисовали с последней очистки: x0, y0, x1, y1 (включительно); пусто — x0 > x1
struct TileBox { uint8_t x0, y0, x1, y1; };
static const TileBox kBoxEmpty{255, 255, 0, 0};
static std::vector<TileBox> gTileBox;
static uint64_t gFrameHash = 0;
static int gStaticFrames = 0;
static UINT gTickMs = 0;            // текущий шаг таймера
static int gFps = 0;                // кадров в секунду: 20 — экономно, 30 — обычно, 60 — плавно
static POINT gCursor{};              // курсор, один раз за кадр
static bool gHiddenFS = false;     // эффекты спрятаны: окно на весь экран и включено «Скрывать снег»
static bool gFullscreenNow = false; // активное окно на весь экран (игра, видео, браузер по F11)
static LARGE_INTEGER gFreq, gLast;
static double gTime = 0;
static double gTopmostTimer = 0;
static int gClipY = INT_MAX;                    // рисовать только выше этой строки
static int gClipX0 = INT_MIN, gClipX1 = INT_MAX; // и только между этими столбцами (бульдозер — в пределах своего монитора)

// ---------------------------------------------------------------- случайные
static uint32_t gRs = 0x9E3779B9u;
static inline uint32_t xr() { gRs ^= gRs << 13; gRs ^= gRs >> 17; gRs ^= gRs << 5; return gRs; }
static inline float frand() { return (xr() >> 8) * (1.0f / 16777216.0f); }
static inline float frange(float a, float b) { return a + (b - a) * frand(); }
static inline float clampf(float v, float a, float b) { return v < a ? a : (v > b ? b : v); }
static const float PI = 3.14159265f;

// ---------------------------------------------------------------- частицы
struct P {
    float x, y, vx, vy, r, a, ph, amp, freq, z;
    bool clump;
    uint8_t type, col;
    float rot, vrot, life;
};
static std::vector<P> gP;
static const size_t kMaxParticles = 5000;

// ---------------------------------------------------------------- сугробы
static const int CW = 2;   // ширина ячейки сугроба, px
struct Decor { float rx, ang, size, age, life; uint8_t kind, col; };   // лист/лепесток на окне
struct Flower { float rx, grow; uint8_t kind, col; };
struct Cap {
    HWND h = nullptr;
    RECT r{};
    std::vector<float> d;        // высота снега по ячейкам
    std::vector<float> base;     // опускание края окна (скруглённые углы)
    std::vector<uint8_t> vis;    // видна ли ячейка
    float roundR = 0;
    bool seen = false;
    bool taskbar = false;
    bool zoomed = false;
    bool noSnow = false;         // сугробы тут выключены: окно нужно только питомцу и праздничным украшениям
    float manTimer = 0, manDelay = 10;
    std::vector<Decor> decor;
    std::vector<Flower> flowers;
    float flowerT = 0;
    int n() const { return (int)d.size(); }
    float edgeY(int j) const { return r.top + (j >= 0 && j < (int)base.size() ? base[j] : 0.0f); }
    float smoothD(int j) const {
        int nn = n();
        if (nn == 0) return 0;
        j = std::max(0, std::min(j, nn - 1));
        float a = d[std::max(j - 1, 0)], b = d[j], e = d[std::min(j + 1, nn - 1)];
        return (a + 2 * b + e) * 0.25f;
    }
    float surfY(int j) const { return edgeY(j) - smoothD(j); }
};
static std::unordered_map<HWND, Cap> gCaps;

struct WI { HWND h; RECT r; bool tb; bool zoomed; bool round; bool topmost; bool noSnow; };   // noSnow — окно только для питомца и украшений
static std::vector<WI> gWins;          // подходящие окна, сверху вниз по Z
static std::vector<Cap*> gCapPtr;      // параллельно gWins
static bool gWinsDirty = true;         // список окон надо собрать заново (что-то открылось, закрылось, сдвинулось)
static bool gWinsMoving = false;       // окно сейчас тащат мышью — список обновляем каждый кадр

static inline float maxDepth(const Cap& c) {
    switch (gSeason) {
    case 1: return (c.taskbar ? 10.0f : 9.0f) * S;    // весенняя трава
    case 2: return (c.taskbar ? 13.0f : 12.0f) * S;   // летняя трава
    case 3: return (c.taskbar ? 11.0f : 9.0f) * S;    // листва
    default: return (c.taskbar ? 16.0f : 13.0f) * S;  // снег
    }
}

static Cap* findCap(HWND h) {
    auto it = gCaps.find(h);
    return it == gCaps.end() ? nullptr : &it->second;
}

// ---------------------------------------------------------------- снежки
enum { B_FLY = 0, B_HELD = 1, B_REST = 2 };
struct Ball {
    int id;
    float x, y, vx, vy, r;
    int state;
    HWND capH;       // на каком окне лежит (если belowId < 0)
    float relX;      // смещение по X относительно окна или нижнего шара
    int belowId;     // на каком шаре лежит
    bool autoMan;
    int face;        // куда смотрит снеговик (+1/-1)
    bool dead;
};
static std::vector<Ball> gBalls;
static int gNextBallId = 1;
static int gHeldId = -1;
static float gHeldVX = 0, gHeldVY = 0;
static POINT gHeldPrev{};
static bool gSwallowLUp = false, gSwallowRUp = false;
static const size_t kMaxBalls = 80;

// плевки снега на «стекле» экрана
struct Splat { float x, y, r, age; uint32_t seed; };
static std::vector<Splat> gSplats;

// бульдозер
struct Dozer {
    bool active = false;
    float x = 0;           // центр корпуса
    int dir = 1;
    float pile = 0;        // сколько снега перед отвалом (площадь, px²)
    float cooldown = 25;
    float puffT = 0;
    bool dumped = false;
    HWND capH = nullptr;
} gDozer;
struct Puff { float x, y, r, age; };
static std::vector<Puff> gPuffs;
static int gDozerNextDir = 1;
static bool gDozerRequested = false;

// ================================================================ рисование
static inline void blendPx(int X, int Y, float r, float g, float b, float a) {
    if (X < 0 || Y < 0 || X >= gW || Y >= gH || Y >= gClipY || X < gClipX0 || X >= gClipX1 || a <= 0.004f) return;
    if (a > 1) a = 1;
#ifdef SUGROB_DEMO
    if (a < 0.35f) return;   // для роликов из Wine: там нет полупрозрачности, полутени выходят тёмными
    a = 1;
#endif
    size_t tk = (size_t)(Y >> kTileShift) * gTW + (X >> kTileShift);
    gTileNow[tk] = 1;
    {
        TileBox& bx = gTileBox[tk];
        uint8_t lx = (uint8_t)(X & ((1 << kTileShift) - 1)), ly = (uint8_t)(Y & ((1 << kTileShift) - 1));
        if (lx < bx.x0) bx.x0 = lx;
        if (lx > bx.x1) bx.x1 = lx;
        if (ly < bx.y0) bx.y0 = ly;
        if (ly > bx.y1) bx.y1 = ly;
    }
    uint32_t& p = gPix[(size_t)Y * gW + X];
    float inv = 1.0f - a;
    int B = (int)(b * a + (p & 255) * inv + 0.5f);
    int G = (int)(g * a + ((p >> 8) & 255) * inv + 0.5f);
    int R = (int)(r * a + ((p >> 16) & 255) * inv + 0.5f);
    int A = (int)(255.0f * a + ((p >> 24) & 255) * inv + 0.5f);
    p = (uint32_t)(std::min(B, 255) | (std::min(G, 255) << 8) | (std::min(R, 255) << 16) | (std::min(A, 255) << 24));
}

// круг со сглаживанием; shade>0 — объёмная заливка (снежки, комья)
static void drawDisc(float cx, float cy, float r, float R, float G, float B,
                     float alpha, float soft, float shade) {
    int x0 = (int)std::floor(cx - r - soft - 1), x1 = (int)std::ceil(cx + r + soft + 1);
    int y0 = (int)std::floor(cy - r - soft - 1), y1 = (int)std::ceil(cy + r + soft + 1);
    if (x1 < 0 || y1 < 0 || x0 >= gW || y0 >= gH) return;
    x0 = std::max(x0, 0); y0 = std::max(y0, 0);
    x1 = std::min(x1, gW - 1); y1 = std::min(y1, gH - 1);
    for (int Y = y0; Y <= y1; ++Y) {
        float dy = Y + 0.5f - cy;
        for (int X = x0; X <= x1; ++X) {
            float dx = X + 0.5f - cx;
            float dist = std::sqrt(dx * dx + dy * dy);
            float cov = clampf((r - dist) / soft + 0.5f, 0.0f, 1.0f);
            if (cov <= 0) continue;
            float l = 1.0f;
            if (shade > 0 && r > 0.5f) {
                float nx = dx / r, ny = dy / r;
                l = 1.0f - shade * clampf(0.45f + 0.45f * nx + 0.6f * ny, 0.0f, 1.0f);
                if (dist > r - 1.1f) l *= 0.86f;   // контур, чтобы было видно на белом
            }
            blendPx(X, Y, R * l, G * l, B * l, alpha * cov);
        }
    }
}

static void drawLine(float x0, float y0, float x1, float y1, float w,
                     float R, float G, float B, float alpha = 0.55f) {
    float len = std::hypot(x1 - x0, y1 - y0);
    int steps = std::max(1, (int)(len / 0.6f));
    for (int i = 0; i <= steps; ++i) {
        float t = (float)i / steps;
        drawDisc(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, w, R, G, B, alpha, 1.0f, 0);
    }
}

// прямоугольник со сглаженными краями (координаты в пикселях буфера)
static void fillRect(float x0, float y0, float x1, float y1, float R, float G, float B, float a = 1.0f) {
    if (x1 < x0) std::swap(x0, x1);
    if (y1 < y0) std::swap(y0, y1);
    int X0 = (int)std::floor(x0), X1 = (int)std::ceil(x1);
    int Y0 = (int)std::floor(y0), Y1 = (int)std::ceil(y1);
    for (int Y = Y0; Y < Y1; ++Y) {
        float cy = std::min(y1, Y + 1.0f) - std::max(y0, (float)Y);
        if (cy <= 0) continue;
        for (int X = X0; X < X1; ++X) {
            float cx = std::min(x1, X + 1.0f) - std::max(x0, (float)X);
            if (cx <= 0) continue;
            blendPx(X, Y, R, G, B, a * cx * cy);
        }
    }
}

// ================================================================ экран
#ifdef SUGROB_MEASURE
#include <psapi.h>
#endif
#include "gpu.h"
static void freeBuffer() {
    if (gMemDC) {
        if (gOldBmp) SelectObject(gMemDC, gOldBmp);
        DeleteDC(gMemDC);
        gMemDC = nullptr;
    }
    if (gDib) { DeleteObject(gDib); gDib = nullptr; }
    gPix = nullptr;
}

static BOOL CALLBACK MonEnum(HMONITOR, HDC, LPRECT r, LPARAM) {
    gMons.push_back(*r);
    return TRUE;
}

// Если панель задач прячется сама, окно эффектов не закрывает строку пикселей у её края: окно ровно во весь
// монитор Windows считает полноэкранным, и спрятанная панель перестаёт выезжать при наведении мыши.
// Без автоскрытия окно — во весь экран, как раньше (иначе Windows может снизить частоту экрана до 60 Гц).
static void virtualArea() {
    gVX = GetSystemMetrics(SM_XVIRTUALSCREEN);
    gVY = GetSystemMetrics(SM_YVIRTUALSCREEN);
    gW  = std::max(1, GetSystemMetrics(SM_CXVIRTUALSCREEN));
    gH  = std::max(1, GetSystemMetrics(SM_CYVIRTUALSCREEN));
    int cutL = 0, cutT = 0, cutR = 0, cutB = 0;
    APPBARDATA ab{};
    ab.cbSize = sizeof(ab);
    if (SHAppBarMessage(ABM_GETSTATE, &ab) & ABS_AUTOHIDE) {
        cutB = 1;
        if (SHAppBarMessage(ABM_GETTASKBARPOS, &ab)) {
            if (ab.uEdge == ABE_LEFT) { cutL = 1; cutB = 0; }
            else if (ab.uEdge == ABE_TOP) { cutT = 1; cutB = 0; }
            else if (ab.uEdge == ABE_RIGHT) { cutR = 1; cutB = 0; }
        }
    }
    gVX += cutL; gVY += cutT;
    gW = std::max(1, gW - cutL - cutR);
    gH = std::max(1, gH - cutT - cutB);
}
static void setupScreen() {
    freeBuffer();
    virtualArea();
    gMons.clear();
    EnumDisplayMonitors(nullptr, nullptr, MonEnum, 0);

    BITMAPINFO bi{};
    bi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bi.bmiHeader.biWidth = gW;
    bi.bmiHeader.biHeight = -gH;
    bi.bmiHeader.biPlanes = 1;
    bi.bmiHeader.biBitCount = 32;
    bi.bmiHeader.biCompression = BI_RGB;
    HDC screen = GetDC(nullptr);
    gMemDC = CreateCompatibleDC(screen);
    void* bits = nullptr;
    gDib = CreateDIBSection(screen, &bi, DIB_RGB_COLORS, &bits, nullptr, 0);
    ReleaseDC(nullptr, screen);
    gPix = (uint32_t*)bits;
    gOldBmp = (HBITMAP)SelectObject(gMemDC, gDib);
    if (gPix) memset(gPix, 0, (size_t)gW * gH * 4);
    gTW = (gW + (1 << kTileShift) - 1) >> kTileShift;
    gTH = (gH + (1 << kTileShift) - 1) >> kTileShift;
    gTileNow.assign((size_t)gTW * gTH, 0);
    gTilePrev.assign((size_t)gTW * gTH, 0);
    gTileBox.assign((size_t)gTW * gTH, kBoxEmpty);
    gFrameHash = 0;
    gWinsDirty = true;
    if (gOverlay)
        SetWindowPos(gOverlay, HWND_TOPMOST, gVX, gVY, gW, gH, SWP_NOACTIVATE);
    if (gGpuOn) gpu::resize(gW, gH);
    gCaps.clear();
    gBalls.clear();
    gHeldId = -1;
    gDozer.active = false;
    gDrewLast = true;  // заставить перерисовать
}

#ifdef SUGROB_MEASURE
static double gMeasUlw = 0;
#endif
static void present(const RECT* dirty = nullptr) {
    if (!gPix) return;
#ifdef SUGROB_MEASURE
    LARGE_INTEGER u0; QueryPerformanceCounter(&u0);
    struct UlwT { LARGE_INTEGER& a; ~UlwT() { LARGE_INTEGER b; QueryPerformanceCounter(&b); gMeasUlw += (b.QuadPart - a.QuadPart) * 1000.0 / gFreq.QuadPart; } } ulwT{u0};
#endif
    if (gGpuOn) { gpu::clearAll(); return; }   // вызывается, когда всё стёрто
    POINT dst{gVX, gVY}, src{0, 0};
    SIZE sz{gW, gH};
    BLENDFUNCTION bf{AC_SRC_OVER, 0, 255, AC_SRC_ALPHA};
    UPDATELAYEREDWINDOWINFO info{};
    info.cbSize = sizeof(info);
    info.pptDst = &dst;
    info.psize = &sz;
    info.hdcSrc = gMemDC;
    info.pptSrc = &src;
    info.pblend = &bf;
    info.dwFlags = ULW_ALPHA;
    info.prcDirty = dirty;
    if (!UpdateLayeredWindowIndirect(gOverlay, &info) && dirty) {
        info.prcDirty = nullptr;   // старые системы: целиком
        UpdateLayeredWindowIndirect(gOverlay, &info);
    }
}

// стереть всё, что было нарисовано в прошлом кадре: в каждой плитке — только место, где рисовали
static void clearDirtyTiles() {
    const int T = 1 << kTileShift;
    for (int ty = 0; ty < gTH; ++ty) {
        for (int tx = 0; tx < gTW; ++tx) {
            TileBox& bx = gTileBox[(size_t)ty * gTW + tx];
            if (bx.x0 > bx.x1) continue;
            int x0 = tx * T + bx.x0, x1 = std::min(gW, tx * T + bx.x1 + 1);
            int y0 = ty * T + bx.y0, y1 = std::min(gH, ty * T + bx.y1 + 1);
            for (int y = y0; y < y1; ++y) memset(gPix + (size_t)y * gW + x0, 0, (size_t)(x1 - x0) * 4);
            bx = kBoxEmpty;
        }
    }
    std::fill(gTileNow.begin(), gTileNow.end(), 0);
}

static void alogFwd(const char* fmt, ...);
static void gpuFallback();
#ifdef SUGROB_MEASURE
// замеры: время частей кадра, сколько данных уходит на экран, загрузка процессора
struct Meas { double gw = 0, cur = 0, upd = 0, clr = 0, drw = 0, pre = 0, bytesCpu = 0, bytesTiles = 0, bytesInst = 0, parts = 0; int frames = 0; DWORD t0 = 0; ULONGLONG cpu0 = 0; };
static Meas gMeas;
static double measMs(const LARGE_INTEGER& a, const LARGE_INTEGER& b) { return (b.QuadPart - a.QuadPart) * 1000.0 / gFreq.QuadPart; }
static ULONGLONG measCpu() { FILETIME c, e, k, u; GetProcessTimes(GetCurrentProcess(), &c, &e, &k, &u);
    return (((ULONGLONG)u.dwHighDateTime << 32) | u.dwLowDateTime) + (((ULONGLONG)k.dwHighDateTime << 32) | k.dwLowDateTime); }
static void measReport() {
    DWORD now = GetTickCount();
    if (!gMeas.t0) { gMeas.t0 = now; gMeas.cpu0 = measCpu(); return; }
    if (now - gMeas.t0 < 5000) return;
    double sec = (now - gMeas.t0) / 1000.0;
    ULONGLONG cpu = measCpu();
    int n = std::max(1, gMeas.frames);
    PROCESS_MEMORY_COUNTERS pm{}; pm.cb = sizeof pm; GetProcessMemoryInfo(GetCurrentProcess(), &pm, sizeof pm);
    alogFwd("MEAS %dx%d fps=%.1f parts=%.0f | ms/frame cursor=%.3f windows=%.3f upd=%.3f clear=%.3f draw=%.3f prep=%.3f | MB/s ulw=%.1f tiles=%.1f inst=%.2f | cpu=%.1f%% mem=%.0fMB",
            gW, gH, gMeas.frames / sec, gMeas.parts / n, gMeas.cur / n, gMeas.gw / n, gMeas.upd / n, gMeas.clr / n, gMeas.drw / n, gMeas.pre / n,
            gMeas.bytesCpu / sec / 1048576, gMeas.bytesTiles / sec / 1048576, gMeas.bytesInst / sec / 1048576,
            (cpu - gMeas.cpu0) / 1e4 / (sec * 1000) * 100, pm.WorkingSetSize / 1048576.0);
    gMeas = Meas(); gMeas.t0 = now; gMeas.cpu0 = cpu;
}
#endif
// видеокарта: отправляем только изменившиеся плитки (сейчас или в прошлом кадре), соседние склеиваем в полосы
static bool gpuPresentTiles() {
    const int T = 1 << kTileShift;
    struct Run { int x0, x1, y0, y1; };
    auto dirty = [](int ty, int tx) { size_t k = (size_t)ty * gTW + tx; return gTilePrev[k] || gTileNow[k]; };
    std::vector<Run> open, done, cur, nopen;
    for (int ty = 0; ty < gTH; ++ty) {
        cur.clear();
        for (int tx = 0; tx < gTW; ++tx) {
            if (!dirty(ty, tx)) continue;
            int a = tx, b = tx, t = tx + 1;
            while (t < gTW) {
                if (dirty(ty, t)) { b = t; ++t; }
                else if (t + 1 < gTW && dirty(ty, t + 1)) { b = t + 1; t += 2; }
                else break;
            }
            cur.push_back({a, b + 1, ty, ty + 1});
            tx = b;
        }
        nopen.clear();
        for (auto& c : cur) {
            bool merged = false;
            for (auto& o : open) if (o.x0 == c.x0 && o.x1 == c.x1 && o.y1 == ty) { o.y1 = ty + 1; nopen.push_back(o); o.x0 = -1; merged = true; break; }
            if (!merged) nopen.push_back(c);
        }
        for (auto& o : open) if (o.x0 >= 0) done.push_back(o);
        open.swap(nopen);
    }
    for (auto& o : open) done.push_back(o);
    if (done.size() > 160) {   // слишком много кусочков — одним прямоугольником
        Run all{INT_MAX, -1, INT_MAX, -1};
        for (auto& r : done) { all.x0 = std::min(all.x0, r.x0); all.x1 = std::max(all.x1, r.x1); all.y0 = std::min(all.y0, r.y0); all.y1 = std::max(all.y1, r.y1); }
        done.assign(1, all);
    }
    for (auto& r : done) {
        RECT rc{r.x0 * T, r.y0 * T, std::min(gW, r.x1 * T), std::min(gH, r.y1 * T)};
        if (!gpu::upload(gPix, gW, rc)) return false;
    }
    return gpu::commit();
}
// отправить кадр на экран; false — кадр такой же, как прошлый, отправлять нечего
static bool presentFrame(bool checkSame) {
    const int T = 1 << kTileShift;
    int bx0 = INT_MAX, by0 = INT_MAX, bx1 = -1, by1 = -1;
    uint64_t h = 1469598103934665603ull;
    size_t nowCount = 0;
    for (int ty = 0; ty < gTH; ++ty)
        for (int tx = 0; tx < gTW; ++tx) {
            size_t k = (size_t)ty * gTW + tx;
            bool now = gTileNow[k], prev = gTilePrev[k];
            if (!now && !prev) continue;
            bx0 = std::min(bx0, tx); by0 = std::min(by0, ty);
            bx1 = std::max(bx1, tx); by1 = std::max(by1, ty);
            if (!now) { h = (h ^ (k * 2654435761u)) * 1099511628211ull; continue; }
            ++nowCount;
            h = (h ^ (k + 0x9e37)) * 1099511628211ull;
            if (!checkSame) continue;   // кадр точно новый — пиксели не сравниваем
            int x0 = tx * T, x1 = std::min(gW, x0 + T), y0 = ty * T, y1 = std::min(gH, y0 + T);
            for (int y = y0; y < y1; ++y) {
                const uint32_t* row = gPix + (size_t)y * gW;
                uint64_t acc = 0;
                for (int x = x0; x < x1; ++x) acc = acc * 31 + row[x];
                h = (h ^ acc) * 1099511628211ull;
            }
        }
    if (bx1 < 0) { gTilePrev.swap(gTileNow); gFrameHash = 0; return false; }   // ни сейчас, ни раньше ничего не было
    bool same = checkSame && h == gFrameHash;
    gFrameHash = checkSame ? h : 0;
    if (same) { gTilePrev.swap(gTileNow); return false; }
#ifdef SUGROB_MEASURE
    {
        size_t dtn = 0;
        for (size_t k = 0; k < gTileNow.size(); ++k) if (gTileNow[k] || gTilePrev[k]) ++dtn;
        gMeas.bytesTiles += (double)dtn * T * T * 4;
        double w = (double)std::min(gW, (bx1 + 1) * T) - bx0 * T, hh = (double)std::min(gH, (by1 + 1) * T) - by0 * T;
        gMeas.bytesCpu += w * hh * 4;
    }
#endif
    if (gGpuOn) {
        bool ok = gpuPresentTiles();
        gTilePrev.swap(gTileNow);
        if (!ok) gpuFallback();
        return true;
    }
    gTilePrev.swap(gTileNow);
    RECT d{bx0 * T, by0 * T, std::min(gW, (bx1 + 1) * T), std::min(gH, (by1 + 1) * T)};
#ifdef SUGROB_PROF
    LARGE_INTEGER a0, a1; QueryPerformanceCounter(&a0);
#endif
    present(&d);
#ifdef SUGROB_PROF
    QueryPerformanceCounter(&a1);
    static double ms = 0, area = 0, tiles = 0; static int n = 0;
    ms += (a1.QuadPart - a0.QuadPart) * 1000.0 / gFreq.QuadPart;
    area += (double)(d.right - d.left) * (d.bottom - d.top) / ((double)gW * gH);
    tiles += (double)nowCount / ((double)gTW * gTH);
    if (++n >= 150) { alogFwd("prof present %.3f ms, dirty rect %.0f%%, drawn tiles %.0f%%", ms / n, area / n * 100, tiles / n * 100); ms = area = tiles = 0; n = 0; }
#endif
    return true;
}

// ---- частые кадры (больше 60 в секунду): обычный таймер Windows так часто не умеет,
// поэтому кадры отсчитывает отдельный поток — точным таймером или по обновлению экрана
#define WM_FASTTICK (WM_APP + 11)
#ifndef CREATE_WAITABLE_TIMER_HIGH_RESOLUTION
#define CREATE_WAITABLE_TIMER_HIGH_RESOLUTION 0x00000002
#endif
static volatile LONG gPaceQuit = 0, gTickPending = 0, gPaceUs = 0;   // gPaceUs = 0 — по кадрам монитора
static HANDLE gPaceThread = nullptr;
static DWORD WINAPI PaceThread(LPVOID) {
    HANDLE t = CreateWaitableTimerExW(nullptr, nullptr, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, TIMER_ALL_ACCESS);
    bool hires = t != nullptr;
    if (!t) { t = CreateWaitableTimerW(nullptr, FALSE, nullptr); timeBeginPeriod(1); }
    LARGE_INTEGER f, next, now;
    QueryPerformanceFrequency(&f);
    QueryPerformanceCounter(&next);
    while (!gPaceQuit) {
        LONG us = gPaceUs;
        if (us <= 0) {
            if (FAILED(DwmFlush())) Sleep(6);   // ждём, пока экран обновится
        } else {
            next.QuadPart += (LONGLONG)us * f.QuadPart / 1000000;
            QueryPerformanceCounter(&now);
            if (next.QuadPart < now.QuadPart) next = now;   // не успели — не копим долг
            LARGE_INTEGER due;
            due.QuadPart = -(LONGLONG)((next.QuadPart - now.QuadPart) * 10000000 / f.QuadPart);
            if (due.QuadPart < 0 && t && SetWaitableTimer(t, &due, 0, nullptr, nullptr, FALSE)) WaitForSingleObject(t, 100);
        }
        if (!InterlockedExchange(&gTickPending, 1)) PostMessageW(gMsgWnd, WM_FASTTICK, 0, 0);
    }
    if (t) CloseHandle(t);
    if (!hires) timeEndPeriod(1);
    return 0;
}
static void stopFastPace() {
    if (!gPaceThread) return;
    InterlockedExchange(&gPaceQuit, 1);
    WaitForSingleObject(gPaceThread, 300);
    CloseHandle(gPaceThread);
    gPaceThread = nullptr;
}
static void startFastPace(LONG us) {
    gPaceUs = us;
    if (gPaceThread) return;
    KillTimer(gMsgWnd, 1);
    gTickMs = 0;
    InterlockedExchange(&gPaceQuit, 0);
    InterlockedExchange(&gTickPending, 0);
    gPaceThread = CreateThread(nullptr, 0, PaceThread, nullptr, 0, nullptr);
    if (gPaceThread) SetThreadPriority(gPaceThread, THREAD_PRIORITY_ABOVE_NORMAL);
}

// частота обновления монитора (самого быстрого)
static int gMonitorHz = 60;
static BOOL CALLBACK HzEnum(HMONITOR m, HDC, LPRECT, LPARAM) {
    MONITORINFOEXW mi{};
    mi.cbSize = sizeof(mi);
    if (GetMonitorInfoW(m, &mi)) {
        DEVMODEW dm{};
        dm.dmSize = sizeof(dm);
        if (EnumDisplaySettingsW(mi.szDevice, ENUM_CURRENT_SETTINGS, &dm) && dm.dmDisplayFrequency > 1)
            gMonitorHz = std::max(gMonitorHz, (int)dm.dmDisplayFrequency);
    }
    return TRUE;
}
static void updateMonitorHz() {
    gMonitorHz = 1;
    EnumDisplayMonitors(nullptr, nullptr, HzEnum, 0);
    if (gMonitorHz < 30) gMonitorHz = 60;
}
static bool liteNow() { return gLightMode || (gOnBattery && gBatteryMode >= 1); }
// «Авто» (0): как у монитора, но не больше 60. Снег падает медленно — на 120–144 кадрах глаз разницы не видит,
// а Windows перерисовывает весь экран на каждый кадр снега: на 144 Гц это было вдвое с лишним больше работы видеокарте
static const int kAutoFpsMax = 60;
static int effectiveFps() { int f = gFps > 0 ? gFps : std::min(gMonitorHz, kAutoFpsMax); return liteNow() ? std::min(f, 30) : f; }
// кадры для живых обоев: 0 — «авто» (обои сами ограничат 60)
static bool validFps(int f) { return f == 0 || f == 20 || f == 30 || f == 60 || f == 90 || f == 120 || f == 144 || f == 165 || f == 240; }

// шаг таймера: 30 кадров в секунду, когда что-то движется, реже — когда всё замерло
static void setPace(UINT ms) {
    if (gPaceThread) stopFastPace();
    if (ms == gTickMs || !gMsgWnd) return;
    // для 60 кадров нужен точный системный таймер — включаем его только на это время
    static bool fine = false;
    bool wantFine = ms < 30;
    if (wantFine != fine) { if (wantFine) timeBeginPeriod(1); else timeEndPeriod(1); fine = wantFine; }
    gTickMs = ms;
    SetTimer(gMsgWnd, 1, ms, nullptr);
}
static bool petOnlyScene();
// сколько кадров нужно сейчас: один питомец — 30 (его анимация покадровая, разницы не видно),
// частицы без видеокарты — не больше 60 (каждый кадр — мегабайты через процессор)
static int activeFps() {
    int f = effectiveFps();
#ifndef SUGROB_SIMGPU
    if (!gGpuSprOn) f = std::min(f, 60);
#endif
    if (petOnlyScene()) f = std::min(f, 30);
    return f;
}
static UINT activePace() { int f = activeFps(); return f >= 60 ? 16 : f <= 20 ? 50 : 33; }
// кадры, пока что-то движется: до 60 — обычным таймером, больше — отдельным потоком
static void applyActivePace() {
    int f = activeFps();
    // до 30 кадров хватает обычного таймера; от 45 — точный: обычный таймер Windows вместо 60 давал около 40 кадров
    if (f < 45) { setPace(activePace()); return; }
    startFastPace(f >= gMonitorHz - 1 ? 0 : 1000000 / f);   // ровно как у монитора — по обновлению экрана, иначе по часам
}

// ================================================================ окна
static bool classIs(const wchar_t* cls, const wchar_t* name) { return wcscmp(cls, name) == 0; }

static bool petActive() { return false; } // Pets are intentionally not part of the embedded edition.
static bool holidayNeedsWindows();
static bool eligible(HWND h, WI& out) {
    if (h == gOverlay || h == gMsgWnd) return false;
    if (!IsWindowVisible(h) || IsIconic(h)) return false;
    wchar_t cls[96] = {0};
    GetClassNameW(h, cls, 95);
    bool tb = classIs(cls, L"Shell_TrayWnd") || classIs(cls, L"Shell_SecondaryTrayWnd");
    out.noSnow = tb ? !gCapsTaskbar : !gCapsOn;   // сугробы выключены пользователем
    if (out.noSnow && !petActive() && !holidayNeedsWindows()) return false;
#ifdef SUGROB_DEBUG
    if (classIs(cls, L"Notepad")) tb = true;
#endif
    if (!tb) {
        if (classIs(cls, L"Progman") || classIs(cls, L"WorkerW") ||
            classIs(cls, L"Windows.UI.Core.CoreWindow") || classIs(cls, L"#32768"))
            return false;
        LONG_PTR ex = GetWindowLongPtrW(h, GWL_EXSTYLE);
        if (ex & WS_EX_TOOLWINDOW) return false;
        if ((ex & WS_EX_TRANSPARENT) && (ex & WS_EX_LAYERED)) return false;
        if (GetWindowTextLengthW(h) == 0) return false;
    }
    RECT wr, r;
    if (!GetWindowRect(h, &wr)) return false;
    if (!tb && (wr.right - wr.left < 100 * S || wr.bottom - wr.top < 50 * S)) return false;
    // запросы к DWM — только для окон, прошедших дешёвые проверки
    DWORD cloaked = 0;
    if (SUCCEEDED(DwmGetWindowAttribute(h, DWMWA_CLOAKED, &cloaked, sizeof(cloaked))) && cloaked)
        return false;
    // DWM даёт рамку без невидимых краёв (Win10/11); если ответ странный — берём обычный
    if (FAILED(DwmGetWindowAttribute(h, DWMWA_EXTENDED_FRAME_BOUNDS, &r, sizeof(r))) ||
        r.left < wr.left - 2 || r.top < wr.top - 2 || r.right > wr.right + 2 || r.bottom > wr.bottom + 2 ||
        r.right - r.left < (wr.right - wr.left) / 2 || r.bottom - r.top < (wr.bottom - wr.top) / 2)
        r = wr;
    int w = r.right - r.left, hh = r.bottom - r.top;
    if (!tb && (w < 100 * S || hh < 50 * S)) return false;
    if (w <= 0 || hh <= 0) return false;
    if (tb) {
        // автоскрываемая панель задач спрятана: на экране от неё пара пикселей у края.
        // Снег на её «крыше» лёг бы поверх окон у нижнего края — пока она спрятана, сугробов на ней нет
        MONITORINFO mi{};
        mi.cbSize = sizeof(mi);
        RECT vis;
        if (GetMonitorInfoW(MonitorFromRect(&r, MONITOR_DEFAULTTONEAREST), &mi) && IntersectRect(&vis, &r, &mi.rcMonitor)) {
            if (std::min(vis.right - vis.left, vis.bottom - vis.top) < (LONG)(12 * S)) return false;
        } else return false;
    }

    out.h = h; out.r = r; out.tb = tb;
    out.topmost = (GetWindowLongPtrW(h, GWL_EXSTYLE) & WS_EX_TOPMOST) != 0;
    out.zoomed = IsZoomed(h) != 0;
    out.round = false;
    if (!tb && !out.zoomed && gCornerR > 0) {
        // скругление окна почти не меняется — спрашиваем раз в 3 секунды
        struct CornerInfo { double t; bool round; };
        static std::unordered_map<HWND, CornerInfo> cache;
        auto it = cache.find(h);
        if (it == cache.end() || gTime - it->second.t > 3.0) {
            if (cache.size() > 400) cache.clear();
            DWORD pref = 0;   // 1 = DWMWCP_DONOTROUND
            bool round = !(SUCCEEDED(DwmGetWindowAttribute(h, SUGROB_DWMWA_WINDOW_CORNER_PREFERENCE, &pref, sizeof(pref))) && pref == 1);
            it = cache.insert_or_assign(h, CornerInfo{gTime, round}).first;
        }
        out.round = it->second.round;
    }
    return true;
}

static BOOL CALLBACK WinEnum(HWND h, LPARAM) {
    WI w;
    if (eligible(h, w)) gWins.push_back(w);
    return TRUE;
}

static void alogFwd(const char* fmt, ...);
static bool isFullscreenForeground() {
    HWND f = GetForegroundWindow();
    bool fs = false;
    if (f && f != gOverlay) {
        wchar_t cls[96] = {0};
        GetClassNameW(f, cls, 95);
        // На весь экран — окно закрывает монитор целиком. Развёрнутое окно с заголовком закрывает его рамкой,
        // но не содержимым: у него проверяем саму «рабочую» часть окна. Так видео на весь экран в браузерах,
        // которые остаются «развёрнутыми» (без F11), прячет снег, а обычное развёрнутое окно — нет,
        // даже при скрытой панели задач
        LONG st = GetWindowLongW(f, GWL_STYLE);
        bool caption = (st & WS_CAPTION) == WS_CAPTION;
        if (!(classIs(cls, L"Progman") || classIs(cls, L"WorkerW") || classIs(cls, L"Shell_TrayWnd") || classIs(cls, L"Shell_SecondaryTrayWnd"))) {
            RECT r;
            MONITORINFO mi{};
            mi.cbSize = sizeof(mi);
            if (GetMonitorInfoW(MonitorFromWindow(f, MONITOR_DEFAULTTONEAREST), &mi)) {
                auto covers = [&](const RECT& x) {
                    return x.left <= mi.rcMonitor.left && x.top <= mi.rcMonitor.top && x.right >= mi.rcMonitor.right && x.bottom >= mi.rcMonitor.bottom;
                };
                if (IsZoomed(f) && caption) {
                    RECT c;
                    if (GetClientRect(f, &c)) {
                        POINT a{c.left, c.top}, b{c.right, c.bottom};
                        ClientToScreen(f, &a);
                        ClientToScreen(f, &b);
                        fs = covers(RECT{a.x, a.y, b.x, b.y});
                    }
                } else if (GetWindowRect(f, &r)) fs = covers(r);
            }
        }
    }
    // так же, как Windows решает, прятать ли уведомления
    QUERY_USER_NOTIFICATION_STATE q = QUNS_ACCEPTS_NOTIFICATIONS;
    if (SUCCEEDED(SHQueryUserNotificationState(&q)) && (q == QUNS_RUNNING_D3D_FULL_SCREEN || q == QUNS_PRESENTATION_MODE)) fs = true;
    static bool last = false;
    if (fs != last) {
        last = fs;
        wchar_t cls[96] = {0}, title[96] = {0};
        RECT r{};
        if (f) { GetClassNameW(f, cls, 95); GetWindowTextW(f, title, 95); GetWindowRect(f, &r); }
        alogFwd("hide=%d (state %d): %ls «%ls» %ld,%ld,%ld,%ld zoomed=%d", fs, (int)q, cls, title, r.left, r.top, r.right, r.bottom, f ? (int)IsZoomed(f) : 0);
    }
    return fs;
}

// активное окно развёрнуто кнопкой «развернуть» (для «Скрывать снег над развёрнутыми окнами»)
static bool isMaximizedForeground() {
    HWND f = GetForegroundWindow();
    if (!f || f == gOverlay || !IsWindowVisible(f) || IsIconic(f) || !IsZoomed(f)) return false;
    wchar_t cls[96] = {0};
    GetClassNameW(f, cls, 95);
    return !(classIs(cls, L"Progman") || classIs(cls, L"WorkerW") || classIs(cls, L"Shell_TrayWnd") || classIs(cls, L"Shell_SecondaryTrayWnd"));
}

// ================================================================ частицы
static void spawnClump(float x, float y, float r, float vx, float vy) {
    if (gP.size() >= kMaxParticles) return;
    P p{};
    p.x = x; p.y = y; p.r = r; p.vx = vx; p.vy = vy; p.a = 1.0f; p.clump = true; p.type = 1;
    gP.push_back(p);
}

// снежок разлетается на комья
static void burstBall(const Ball& b, float vxBias = 0, float vyBias = 0) {
    int cnt = (int)clampf(b.r / S * 1.4f, 5, 34);
    for (int i = 0; i < cnt; ++i) {
        float a = frange(0, 2 * PI);
        float sp = frange(40, 170) * S;
        spawnClump(b.x + std::cos(a) * b.r * 0.5f, b.y + std::sin(a) * b.r * 0.5f,
                   clampf(b.r * frange(0.12f, 0.3f), 1.0f * S, 3.6f * S),
                   std::cos(a) * sp + vxBias * 0.3f, std::sin(a) * sp - 80 * S + vyBias * 0.2f);
    }
}

static Ball* ballById(int id) {
    if (id < 0) return nullptr;
    for (auto& b : gBalls) if (b.id == id && !b.dead) return &b;
    return nullptr;
}

static Ball* ballAbove(int id) {
    for (auto& b : gBalls) if (!b.dead && b.state == B_REST && b.belowId == id) return &b;
    return nullptr;
}

static Ball& newBall(float x, float y, float r, int state) {
    if (gBalls.size() >= kMaxBalls) {   // выкидываем самый старый лежащий шар
        for (auto& b : gBalls)
            if (!b.dead && b.state == B_REST && !ballAbove(b.id)) { b.dead = true; burstBall(b); break; }
        gBalls.erase(std::remove_if(gBalls.begin(), gBalls.end(), [](const Ball& b) { return b.dead; }), gBalls.end());
    }
    Ball b{};
    b.id = gNextBallId++;
    b.x = x; b.y = y; b.r = r; b.state = state;
    b.belowId = -1; b.capH = nullptr;
    b.face = (xr() & 1) ? 1 : -1;
    gBalls.push_back(b);
    return gBalls.back();
}

// ================================================================ физика сугробов
static void shakeRange(Cap& c, int j0, int j1, float pushX) {
    if (gSeason != 0) return;
    j0 = std::max(j0, 0);
    j1 = std::min(j1, c.n());
    for (int j = j0; j < j1; j += 3) {
        float mass = 0;
        int cnt = 0;
        bool vis = false;
        for (int k = j; k < std::min(j + 3, j1); ++k) {
            mass += c.d[k]; ++cnt;
            if (k < (int)c.vis.size() && c.vis[k]) vis = true;
        }
        if (!vis || mass * CW < 3.0f * S) continue;
        float avg = mass / cnt;
        float x = c.r.left + (j + 1.5f) * CW;
        float rr = clampf(std::sqrt(mass * CW / PI) * 0.75f, 1.0f * S, 3.4f * S);
        spawnClump(x + frange(-1, 1), c.edgeY(j) - avg * 0.5f, rr,
                   pushX + frange(-35, 35) * S, frange(-90, 5) * S);
    }
}

// шары, лежащие на окне, слетают
static void releaseBallsOn(Cap& c, int j0, int j1) {
    for (auto& b : gBalls) {
        if (b.dead || b.state != B_REST || b.belowId >= 0 || b.capH != c.h) continue;
        int j = (int)((b.x - c.r.left) / CW);
        if (j < j0 || j >= j1) continue;
        b.state = B_FLY;
        b.vx = frange(-60, 60) * S;
        b.vy = frange(-160, -40) * S;
        b.capH = nullptr;
    }
}

static void seasonShake(Cap& c, float pushX);
static void shakeAll(Cap& c, float pushX = 0) {
    if (gSeason != 0) {   // не зима: листья/лепестки/цветы слетают, трава отрастёт заново
        seasonShake(c, pushX);
        std::fill(c.d.begin(), c.d.end(), 0.0f);
        return;
    }
    shakeRange(c, 0, c.n(), pushX);
    releaseBallsOn(c, INT_MIN, INT_MAX);
    std::fill(c.d.begin(), c.d.end(), 0.0f);
}

static void relax(Cap& c, int j) {
    int n = c.n();
    if (n == 0) return;
    int lo = std::max(0, j - 18), hi = std::min(n - 1, j + 18);
    const float repose = CW * 0.45f;
    for (int it = 0; it < 6; ++it) {
        for (int k = lo; k < hi; ++k) {
            float diff = c.d[k] - c.d[k + 1];
            if (diff > repose) {
                float m = (diff - repose) * 0.5f;
                c.d[k] -= m; c.d[k + 1] += m;
            } else if (-diff > repose) {
                float m = (-diff - repose) * 0.5f;
                c.d[k + 1] -= m; c.d[k] += m;
            }
        }
    }
    float md = maxDepth(c);
    for (int k = lo; k <= hi; ++k) {
        float edge = (std::min(k, n - 1 - k) + 0.6f) * CW * 0.9f + 0.6f;
        float lim = std::min(md, edge);
        if (c.d[k] > lim) c.d[k] = lim;
    }
}

static void deposit(Cap& c, int j, float amt) {
    // снег ложится мягким бугорком на несколько ячеек
    static const float w[9] = {0.03f, 0.07f, 0.12f, 0.17f, 0.22f, 0.17f, 0.12f, 0.07f, 0.03f};
    int n = c.n();
    for (int k = -4; k <= 4; ++k) {
        int t = j + k;
        if (t >= 0 && t < n) c.d[t] += amt * w[k + 4];
    }
    relax(c, j);
}

static void computeBase(Cap& c) {
    int n = c.n();
    c.base.assign(n, 0.0f);
    float R = c.roundR;
    if (R <= 0) return;
    float width = (float)(c.r.right - c.r.left);
    for (int j = 0; j < n; ++j) {
        float xc = (j + 0.5f) * CW;
        float dx = std::min(xc, width - xc);
        if (dx < R) {
            float t = R - dx;
            c.base[j] = R - std::sqrt(std::max(0.0f, R * R - t * t));
        }
    }
}

static bool holidayNeedsWindows();
// окна открыли, закрыли, свернули, переключились или начали тащить — список собираем заново со следующего кадра
static HWINEVENTHOOK gWinHook[3] = {};
static void CALLBACK WinsEvent(HWINEVENTHOOK, DWORD ev, HWND h, LONG idObject, LONG, DWORD, DWORD) {
    if (ev == EVENT_SYSTEM_MOVESIZESTART) gWinsMoving = true;
    else if (ev == EVENT_SYSTEM_MOVESIZEEND) gWinsMoving = false;
    if (idObject != OBJID_WINDOW || (h && h == gOverlay)) return;
    gWinsDirty = true;
}
static void winsHook(bool on) {
    if (on && !gWinHook[0]) {
        gWinHook[0] = SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_MINIMIZEEND, nullptr, WinsEvent, 0, 0, WINEVENT_OUTOFCONTEXT);
        gWinHook[1] = SetWinEventHook(EVENT_OBJECT_CREATE, EVENT_OBJECT_REORDER, nullptr, WinsEvent, 0, 0, WINEVENT_OUTOFCONTEXT);
        gWinHook[2] = SetWinEventHook(EVENT_OBJECT_CLOAKED, EVENT_OBJECT_UNCLOAKED, nullptr, WinsEvent, 0, 0, WINEVENT_OUTOFCONTEXT);
    } else if (!on && gWinHook[0]) {
        for (auto& k : gWinHook) if (k) { UnhookWinEvent(k); k = nullptr; }
    }
}
static void gatherWindows(float dt) {
    // перебор всех окон — самое дорогое в кадре; делаем его, только когда что-то поменялось,
    // пока окно тащат мышью, и для страховки 10 раз в секунду (развернули, сменили размер кнопкой)
    static double age = 1e9, acc = 0;
    static int sig = -1;
    winsHook(true);
    age += dt; acc += dt;
    int s = (anyCaps() ? 1 : 0) | (holidayNeedsWindows() ? 2 : 0) | (petActive() ? 4 : 0) | (gCapsOn ? 8 : 0) | (gCapsTaskbar ? 16 : 0) |
            ((int)gCornerR << 5) | ((int)gMons.size() << 20);
    if (!gWinsDirty && !gWinsMoving && age < 0.1 && s == sig && gCaps.size() == gWins.size()) return;
    gWinsDirty = false;
    sig = s; age = 0;
    dt = (float)acc; acc = 0;
    gWins.clear();
    if (anyCaps() || holidayNeedsWindows() || petActive()) EnumWindows(WinEnum, 0);

    for (auto& kv : gCaps) kv.second.seen = false;
    gCapPtr.assign(gWins.size(), nullptr);

    for (size_t i = 0; i < gWins.size(); ++i) {
        const WI& w = gWins[i];
        int n = std::max(1, (int)((w.r.right - w.r.left) / CW));
        float wantR = w.round ? gCornerR : 0.0f;
        auto it = gCaps.find(w.h);
        if (it == gCaps.end()) {
            Cap c;
            c.h = w.h;
            c.r = w.r; c.taskbar = w.tb;
            c.d.assign(n, 0.0f); c.vis.assign(n, 0);
            c.manDelay = frange(6, 18);
            c.roundR = wantR;
            computeBase(c);
            it = gCaps.emplace(w.h, std::move(c)).first;
        } else {
            Cap& c = it->second;
            if (c.r.top != w.r.top || c.r.left != w.r.left) {
                float push = (float)((w.r.left - c.r.left) / std::max(dt, 0.016f)) * 0.25f;
                push = clampf(push, -400 * S, 400 * S);
                shakeAll(c, push);
                c.r = w.r;
                c.d.assign(n, 0.0f);
                c.vis.assign(n, 0);
                c.roundR = wantR;
                computeBase(c);
            } else if (c.r.right != w.r.right || c.roundR != wantR) {
                if (n < c.n()) {
                    shakeRange(c, n - 8, c.n(), 0);
                    releaseBallsOn(c, n - 8, INT_MAX);
                }
                c.d.resize(n, 0.0f);
                c.vis.resize(n, 0);
                c.r = w.r;
                c.roundR = wantR;
                computeBase(c);
                for (int k = std::max(0, n - 10); k < n; ++k) c.d[k] = 0;   // у нового правого угла
                if (n > 0) relax(c, n - 1);
            } else {
                c.r = w.r;
            }
            c.zoomed = w.zoomed;
        }
        it->second.seen = true;
        it->second.taskbar = w.tb;
        if (w.noSnow && !it->second.noSnow) {   // сугробы выключили — всё с окна осыпается
            shakeAll(it->second);
            it->second.decor.clear(); it->second.flowers.clear();
        }
        it->second.noSnow = w.noSnow;
        gCapPtr[i] = &it->second;
    }

    // окна, которые закрыли/свернули — снег осыпается
    for (auto it = gCaps.begin(); it != gCaps.end();) {
        if (!it->second.seen) {
            shakeAll(it->second);
            it = gCaps.erase(it);
        } else ++it;
    }

    // видимость ячеек: в пределах монитора и не закрыто окнами выше по Z
    for (size_t i = 0; i < gWins.size(); ++i) {
        Cap& c = *gCapPtr[i];
        int n = c.n();
        std::fill(c.vis.begin(), c.vis.end(), 0);
        LONG top = c.r.top, left = c.r.left;
        auto mark = [&](LONG a, LONG b, uint8_t v) {
            int j0 = (int)std::floor((double)(a - left) / CW);
            int j1 = (int)std::ceil((double)(b - left) / CW);
            j0 = std::max(j0, 0); j1 = std::min(j1, n);
            for (int j = j0; j < j1; ++j) c.vis[j] = v;
        };
        for (const RECT& m : gMons)
            if (top - 1 >= m.top && top - 1 < m.bottom)
                mark(std::max(left, m.left), std::min(c.r.right, m.right), 1);
        for (size_t k = 0; k < i; ++k) {
            const RECT& a = gWins[k].r;
            if (c.taskbar) {   // панель задач всегда поверх обычных окон
                if (!gWins[k].topmost || gWins[k].tb) continue;
                if (!(a.top < top && a.bottom > top + 1)) continue;
            } else if (!(a.top < top + 2 && a.bottom > top - 2)) continue;
            mark(std::max(left, a.left), std::min(c.r.right, a.right), 0);
        }
    }
}

// какой сугроб под точкой (x) — первый сверху по Z, видимый
static bool capAt(float x, Cap*& out, int& j) {
    for (size_t i = 0; i < gWins.size(); ++i) {
        Cap* c = gCapPtr[i];
        if (!c || c->noSnow) continue;
        if (x < c->r.left || x >= c->r.right) continue;
        int k = (int)((x - c->r.left) / CW);
        if (k < 0 || k >= c->n() || !c->vis[k]) continue;
        out = c; j = k;
        return true;
    }
    return false;
}

// то же, но выбирает окно, у верхнего края которого сейчас курсор (панель задач не перекрывает остальные)
static bool capAtXY(float x, float y, Cap*& out, int& j) {
    for (size_t i = 0; i < gWins.size(); ++i) {
        Cap* c = gCapPtr[i];
        if (!c || c->noSnow) continue;
        if (x < c->r.left || x >= c->r.right) continue;
        int k = (int)((x - c->r.left) / CW);
        if (k < 0 || k >= c->n() || !c->vis[k]) continue;
        float edge = c->edgeY(k);
        if (y < edge - c->d[k] - 14 * S || y > edge + 6 * S) continue;
        out = c; j = k;
        return true;
    }
    return false;
}

// проверка, упала ли частица на сугроб
static bool collide(P& p, float yPrev) {
    for (size_t i = 0; i < gWins.size(); ++i) {
        Cap* c = gCapPtr[i];
        if (!c || c->noSnow) continue;
        const RECT& r = c->r;
        if (p.x < r.left || p.x >= r.right) continue;
        int j = (int)((p.x - r.left) / CW);
        if (j < 0 || j >= c->n() || !c->vis[j]) continue;
        float surf = c->edgeY(j) - c->d[j];
        float b0 = yPrev + p.r * 0.5f, b1 = p.y + p.r * 0.5f;
        if (b0 <= surf && b1 > surf) {
            float amt = p.clump ? p.r * p.r * 0.55f / S : p.r * 0.85f;
            deposit(*c, j, amt * frange(0.7f, 1.3f));
            return true;
        }
    }
    return false;
}

// Weather data is provided by the embedded Open-Meteo client below.
static float weatherWindX();
static int weatherRainState();
static bool weatherThunderNow();
static bool weatherSnowNow();
// интернет-радио (extras.h)
#include "seasons.h"
#include "holidays.h"
#include "sky.h"
#include "gpudraw.h"
#include "trail.h"

static void spawnFlakes(float dt) {
    if (gSeason != SEA_WINTER) { seasonSpawn(dt); return; }
    static float acc = 0;
    if (!gSnowOn) { acc = 0; return; }
    float rate = 38.0f * std::pow(gIntensityPct / 50.0f, 1.4f) * (gW / 1000.0f) / S;
    acc += rate * dt;
    float blizz = gIntensityPct > 75 ? 1.35f : 1.0f;
    while (acc >= 1.0f) {
        acc -= 1.0f;
        if (gP.size() >= kMaxParticles) continue;
        P p{};
        float z = frand();
        p.z = z;
        p.r = (0.7f + 2.1f * z * z) * S;
        p.a = 0.45f + 0.5f * z;
        p.x = gVX + frange(-150 * S, gW + 150 * S);
        p.y = gVY - p.r - frange(0, 20);
        p.vy = (22 + 50 * z) * S * blizz;
        p.amp = frange(5, 16) * S;
        p.freq = frange(0.5f, 1.4f);
        p.ph = frange(0, 6.283f);
        p.clump = false;
        gP.push_back(p);
    }
}

static void updateParticles(float dt) {
    float wind = baseWind();
    float windY = baseWindY();
    gWindYNow = windY;
    float bottom = (float)(gVY + gH);
    size_t w = 0;
    for (size_t i = 0; i < gP.size(); ++i) {
        P p = gP[i];
        if (p.type >= T_LEAF) {
            if (!seasonUpdateP(p, dt, wind)) gP[w++] = p;
            continue;
        }
        float yPrev = p.y;
        if (p.clump) {
            p.vy += 950 * S * dt;
            p.vx *= (1.0f - 0.8f * dt);
            p.x += p.vx * dt;
            p.y += p.vy * dt;
        } else {
            p.ph += p.freq * dt * 6.283f * 0.35f;
            p.x += (wind * (0.4f + 0.8f * p.z) + std::cos(p.ph) * p.amp * p.freq) * dt;
            p.y += (p.vy + windY * (0.4f + 0.8f * p.z)) * dt;
        }
        bool dead = false;
        if (p.y - p.r > bottom || p.x < gVX - 300 * S || p.x > gVX + gW + 300 * S) dead = true;
        else if (anyCaps() && collide(p, yPrev)) dead = true;
        if (!dead) gP[w++] = p;
    }
    gP.resize(w);
}

// ================================================================ снежки и снеговики
static void addSplat(float x, float y, float r) {
    if (gSplats.size() >= 30) gSplats.erase(gSplats.begin());
    gSplats.push_back({x, y, r, 0.0f, xr()});
}

// попробовать набрать снег из сугроба в точке (x,y); возвращает радиус снежка
static float scoopAt(float x, float y) {
    Cap* c; int j;
    if (!capAtXY(x, y, c, j)) return 0;
    float surf = c->surfY(j), edge = c->edgeY(j);
    if (y < surf - 4 * S || y > edge + 2 * S || c->d[j] < 1.5f * S) return 0;
    float area = 0;
    int R = (int)(7 * S);
    for (int k = j - R; k <= j + R; ++k) {
        if (k < 0 || k >= c->n() || !c->vis[k]) continue;
        float fall = 1.0f - std::fabs((float)(k - j)) / (R + 1);
        float take = c->d[k] * clampf(fall * 1.6f, 0.0f, 1.0f);
        c->d[k] -= take;
        area += take * CW;
    }
    relax(*c, j);
    if (area < 12 * S * S) return 0;
    return std::max(4.0f * S, std::sqrt(area / PI) * 1.15f);
}

// по шару в точке — для подбора
static Ball* ballAtPoint(float x, float y) {
    Ball* best = nullptr;
    for (auto& b : gBalls) {
        if (b.dead || b.state != B_REST) continue;
        float dx = x - b.x, dy = y - b.y;
        if (dx * dx + dy * dy <= (b.r + 2 * S) * (b.r + 2 * S))
            if (!best || b.y < best->y) best = &b;   // верхний из стопки
    }
    return best;
}

static bool snowAtPoint(float x, float y) {
    Cap* c; int j;
    if (!capAtXY(x, y, c, j)) return false;
    return c->d[j] >= 1.5f * S && y >= c->surfY(j) - 4 * S && y <= c->edgeY(j) + 2 * S;
}

// хук мыши: ловим нажатия только по снегу, всё остальное проходит как обычно
static LRESULT CALLBACK MouseHook(int code, WPARAM wp, LPARAM lp) {
    if (code == HC_ACTION && gInteract && !gHiddenFS && gPix) {
        auto* m = (MSLLHOOKSTRUCT*)lp;
        float x = (float)m->pt.x, y = (float)m->pt.y;
        switch (wp) {
        case WM_LBUTTONDOWN: {
            if (gSeason != SEA_WINTER) {
                if (seasonMouseDown(x, y)) { gSwallowLUp = true; return 1; }
                break;
            }
            if (gHeldId >= 0) break;
            Ball* b = ballAtPoint(x, y);
            if (b) {
                b->state = B_HELD;
                b->belowId = -1; b->capH = nullptr;
                gHeldId = b->id;
            } else if (snowAtPoint(x, y)) {
                float r = scoopAt(x, y);
                if (r <= 0) break;
                gHeldId = newBall(x, y, r, B_HELD).id;
            } else break;
            gHeldVX = gHeldVY = 0;
            gHeldPrev = m->pt;
            gSwallowLUp = true;
            return 1;
        }
        case WM_LBUTTONUP:
            gRaking = false;
            if (gSwallowLUp) {
                gSwallowLUp = false;
                if (Ball* b = ballById(gHeldId)) {
                    b->state = B_FLY;
                    b->x = x; b->y = y;
                    b->vx = clampf(gHeldVX, -2600 * S, 2600 * S);
                    b->vy = clampf(gHeldVY, -2600 * S, 2600 * S);
                }
                gHeldId = -1;
                return 1;
            }
            break;
        case WM_RBUTTONDOWN:
            if (gHeldId >= 0) {   // бросок прямо в экран
                if (Ball* b = ballById(gHeldId)) {
                    addSplat(x, y, std::max(14.0f * S, b->r * 1.8f));
                    b->dead = true;
                }
                gHeldId = -1;
                gSwallowRUp = true;
                // кнопку левую ещё держат — её отпускание тоже проглотим (gSwallowLUp остаётся)
                return 1;
            }
            break;
        case WM_RBUTTONUP:
            if (gSwallowRUp) { gSwallowRUp = false; return 1; }
            break;
        }
    }
    return CallNextHookEx(gMouseHook, code, wp, lp);
}

static void setHook(bool on) {
    if (on && !gMouseHook)
        gMouseHook = SetWindowsHookExW(WH_MOUSE_LL, MouseHook, gInst, 0);
    else if (!on && gMouseHook) {
        UnhookWindowsHookEx(gMouseHook);
        gMouseHook = nullptr;
        if (Ball* b = ballById(gHeldId)) { b->state = B_FLY; b->vx = b->vy = 0; }
        gHeldId = -1;
        gSwallowLUp = gSwallowRUp = false;
    }
}

static void splatBallOnCap(Ball& b, Cap* c, int j) {
    if (c) deposit(*c, j, PI * b.r * b.r * 0.35f / CW);
    burstBall(b, b.vx, 0);
    b.dead = true;
}

static void updateBalls(float dt) {
    // держим в руке: следует за курсором и катится по снегу
    if (Ball* h = ballById(gHeldId)) {
        POINT pt;
        GetCursorPos(&pt);
        float ivx = (pt.x - gHeldPrev.x) / std::max(dt, 0.001f);
        float ivy = (pt.y - gHeldPrev.y) / std::max(dt, 0.001f);
        gHeldVX = gHeldVX * 0.45f + ivx * 0.55f;
        gHeldVY = gHeldVY * 0.45f + ivy * 0.55f;
        gHeldPrev = pt;
        h->x = (float)pt.x; h->y = (float)pt.y;
        // налипание снега
        float grow = 0;
        for (size_t i = 0; i < gWins.size(); ++i) {
            Cap* c = gCapPtr[i];
            if (!c || c->noSnow) continue;
            if (h->x + h->r < c->r.left || h->x - h->r >= c->r.right) continue;
            int j0 = std::max(0, (int)((h->x - h->r - c->r.left) / CW));
            int j1 = std::min(c->n() - 1, (int)((h->x + h->r - c->r.left) / CW));
            for (int j = j0; j <= j1; ++j) {
                if (!c->vis[j] || c->d[j] <= 0.3f) continue;
                float surf = c->edgeY(j) - c->d[j];
                float bottom = h->y + h->r;
                if (bottom > surf && h->y < c->edgeY(j)) {
                    float take = std::min(c->d[j], (bottom - surf) * 0.35f);
                    c->d[j] -= take;
                    grow += take * CW;
                }
            }
        }
        if (grow > 0) h->r = std::min(30.0f * S, std::sqrt(h->r * h->r + grow / PI * 0.9f));
    } else {
        gHeldId = -1;
    }

    // лежащие: пересчитать позицию снизу вверх
    for (auto& b : gBalls) {
        if (b.dead || b.state != B_REST || b.belowId >= 0) continue;
        Cap* c = findCap(b.capH);
        if (!c) { b.state = B_FLY; b.vx = b.vy = 0; continue; }
        b.x = c->r.left + b.relX;
        int j = (int)(b.relX / CW);
        if (j < 0 || j >= c->n()) { b.state = B_FLY; b.vx = b.vy = 0; continue; }
        b.y = c->surfY(j) - b.r * 0.8f;
    }
    for (int pass = 0; pass < 6; ++pass) {
        for (auto& b : gBalls) {
            if (b.dead || b.state != B_REST || b.belowId < 0) continue;
            Ball* d = ballById(b.belowId);
            if (!d || d->state != B_REST) { b.state = B_FLY; b.vx = 0; b.vy = 0; b.belowId = -1; continue; }
            b.x = d->x + b.relX;
            b.y = d->y - d->r - b.r * 0.78f;
        }
    }

    // тает, если снегопад выключен
    if (!gSnowOn) {
        for (auto& b : gBalls) {
            if (b.dead || b.state == B_HELD) continue;
            b.r -= 0.3f * S * dt;
            if (b.r < 1.5f * S) b.dead = true;
        }
    }

    // летящие
    float bottom = (float)(gVY + gH);
    for (size_t bi = 0; bi < gBalls.size(); ++bi) {
        Ball& b = gBalls[bi];
        if (b.dead || b.state != B_FLY) continue;
        float y0 = b.y;
        b.vy += 950 * S * dt;
        b.vx *= (1.0f - 0.25f * dt);
        b.x += b.vx * dt;
        b.y += b.vy * dt;
        float speedOk = (b.vy < 650 * S && std::fabs(b.vx) < 380 * S);

        // края экрана: отскок или плевок по стеклу
        float L = (float)gVX + b.r, Rr = (float)(gVX + gW) - b.r;
        if (b.x < L || b.x > Rr) {
            if (std::fabs(b.vx) > 700 * S) {
                addSplat(b.x < L ? (float)gVX + b.r * 0.6f : (float)(gVX + gW) - b.r * 0.6f, b.y, b.r * 1.5f + 4 * S);
                b.dead = true;
                continue;
            }
            b.x = clampf(b.x, L, Rr);
            b.vx = -b.vx * 0.45f;
        }
        if (b.y - b.r > bottom) { b.dead = true; continue; }

        // на другой лежащий шар
        bool done = false;
        if (b.vy > 0) {
            for (auto& o : gBalls) {
                if (o.dead || o.state != B_REST || o.id == b.id) continue;
                float dx = b.x - o.x, dy = b.y - o.y;
                float rr = (b.r + o.r) * 0.92f;
                if (dx * dx + dy * dy < rr * rr && b.y < o.y) {
                    if (speedOk) {
                        Ball* top = &o;
                        while (Ball* a = ballAbove(top->id)) top = a;
                        b.state = B_REST;
                        b.belowId = top->id;
                        b.relX = clampf(b.x - top->x, -top->r * 0.5f, top->r * 0.5f) * 0.25f;
                        b.vx = b.vy = 0;
                    } else {
                        burstBall(b, b.vx, 0);
                        b.dead = true;
                    }
                    done = true;
                    break;
                }
            }
        }
        if (done) continue;

        // на сугроб
        if (b.vy > 0) {
            Cap* c; int j;
            if (capAt(b.x, c, j)) {
                float surf = c->surfY(j);
                float b0 = y0 + b.r * 0.8f, b1 = b.y + b.r * 0.8f;
                if (b0 <= surf + 1 && b1 > surf) {
                    if (speedOk) {
                        b.state = B_REST;
                        b.capH = c->h;
                        b.relX = b.x - c->r.left;
                        b.belowId = -1;
                        b.vx = b.vy = 0;
                    } else {
                        splatBallOnCap(b, c, j);
                    }
                }
            }
        }
    }

    gBalls.erase(std::remove_if(gBalls.begin(), gBalls.end(), [](const Ball& b) { return b.dead; }), gBalls.end());

    for (auto& s : gSplats) s.age += dt;
    gSplats.erase(std::remove_if(gSplats.begin(), gSplats.end(), [](const Splat& s) { return s.age > 9.0f; }), gSplats.end());
}

static int stackBaseCount(const Cap& c, bool onlyAuto) {
    int n = 0;
    for (auto& b : gBalls)
        if (!b.dead && b.state == B_REST && b.belowId < 0 && b.capH == c.h && (!onlyAuto || b.autoMan)) ++n;
    return n;
}

static void spawnAutoSnowman(Cap& c, float mx) {
    float sc = frange(0.85f, 1.15f) * S;
    Ball& b1 = newBall(mx, 0, 5.6f * sc, B_REST);
    b1.capH = c.h; b1.relX = mx - c.r.left; b1.autoMan = true;
    int id1 = b1.id;
    Ball& b2 = newBall(mx, 0, 4.1f * sc, B_REST);
    b2.belowId = id1; b2.relX = 0; b2.autoMan = true;
    int id2 = b2.id;
    Ball& b3 = newBall(mx, 0, 3.0f * sc, B_REST);
    b3.belowId = id2; b3.relX = 0; b3.autoMan = true;
}

static void updateCapsTime(float dt) {
    for (size_t i = 0; i < gWins.size(); ++i) {
        Cap& c = *gCapPtr[i];
        if (c.noSnow) continue;
        int n = c.n();
        float md = maxDepth(c);

        if (gSeason != SEA_WINTER) { capGrow(c, dt); continue; }
        if (!gSnowOn) {   // снег тает
            float melt = 0.9f * S * dt;
            for (float& v : c.d) v = std::max(0.0f, v - melt);
        }

        float sum = 0; int visN = 0;
        for (int j = 0; j < n; ++j) if (c.vis[j]) { sum += c.d[j]; ++visN; }
        float avg = visN ? sum / visN : 0;

        if (!gMenOn || !gSnowOn) continue;
        int maxMen = (visN * CW > 900 * S) ? 2 : 1;
        if (visN * CW > 170 * S && avg > 0.72f * md && stackBaseCount(c, true) < maxMen) {
            c.manTimer += dt;
            if (c.manTimer >= c.manDelay) {
                c.manTimer = 0;
                c.manDelay = frange(10, 30);
                int margin = (int)(14 * S / CW) + 2;
                for (int tries = 0; tries < 12; ++tries) {
                    int j = margin + (int)(frand() * std::max(1, n - 2 * margin));
                    if (j - margin < 0 || j + margin >= n) continue;
                    bool ok = true;
                    for (int k = j - margin; k <= j + margin; ++k)
                        if (!c.vis[k] || c.d[k] < 0.6f * md) { ok = false; break; }
                    float mx = c.r.left + (j + 0.5f) * CW;
                    for (auto& b : gBalls)
                        if (!b.dead && b.state == B_REST && b.belowId < 0 && b.capH == c.h &&
                            std::fabs(b.x - mx) < 60 * S) ok = false;
                    if (ok) { spawnAutoSnowman(c, mx); break; }
                }
            }
        }
    }
}

// ================================================================ бульдозер
static bool onPrimaryMonitor(const RECT& r) {
    MONITORINFO mi{sizeof(mi)};
    return GetMonitorInfoW(MonitorFromRect(&r, MONITOR_DEFAULTTONEAREST), &mi) && (mi.dwFlags & MONITORINFOF_PRIMARY);
}
static Cap* dozerCap() {
    // сначала панель задач главного монитора, потом остальные
    for (int pass = 0; pass < 2; ++pass)
    for (size_t i = 0; i < gWins.size(); ++i) {
        Cap* c = gCapPtr[i];
        if (!c || !c->taskbar || c->noSnow) continue;
        if (pass == 0 && !onPrimaryMonitor(c->r)) continue;
        int w = c->r.right - c->r.left, h = c->r.bottom - c->r.top;
#ifndef SUGROB_DEBUG
        if (w < h * 3) continue;   // вертикальная панель — не катаемся
#endif
        int v = 0;
        for (auto x : c->vis) v += x;
        if (v * CW < 200 * S) continue;
        return c;
    }
    return nullptr;
}

static bool dozerMows() { return gSeason == SEA_SPRING || gSeason == SEA_SUMMER; }

// комок снега или подброшенный лист — смотря по сезону
static void spawnPileBit(float x, float y, float r, float vx, float vy) {
    if (gSeason == SEA_AUTUMN) {
        if (gP.size() >= kMaxParticles) return;
        P p = makeP(T_LEAF);
        p.r = frange(3.0f, 5.2f) * S; p.col = (uint8_t)(xr() % 5);
        p.x = x; p.y = y; p.vx = vx; p.vrot = std::min(vy, -60 * S); p.life = -1;
        p.vy = frange(30, 55) * S; p.amp = frange(25, 50) * S; p.freq = frange(0.35f, 0.7f);
        p.ph = frange(0, 6.28f); p.rot = frange(0, 6.28f); p.z = frand();
        gP.push_back(p);
    } else spawnClump(x, y, r, vx, vy);
}

static void dumpPile(float x, float y, int dir) {
    float area = gDozer.pile;
    int cnt = (int)clampf(area / (6 * S * S), 0, 60);
    if (gSeason == SEA_AUTUMN) cnt = std::min(cnt, 35);
    for (int i = 0; i < cnt; ++i)
        spawnPileBit(x + frange(-4, 4) * S, y - frange(0, 10) * S, frange(1.4f, 3.4f) * S,
                     dir * frange(30, 140) * S, frange(-120, 0) * S);
    gDozer.pile = 0;
}

static void updateDozer(float dt) {
    const float D = 1.25f * S;   // масштаб бульдозера
    for (auto& p : gPuffs) { p.age += dt; p.y -= 14 * S * dt; p.r += 3 * S * dt; p.x -= gDozer.dir * 6 * S * dt; }
    gPuffs.erase(std::remove_if(gPuffs.begin(), gPuffs.end(), [](const Puff& p) { return p.age > 1.3f; }), gPuffs.end());

    Cap* c = dozerCap();
    if (!gDozer.active) {
        gDozer.cooldown -= dt;
        gDozerTimer += dt;
        if (!c) { gDozerRequested = false; return; }
        bool go = gDozerRequested;
        if (!go && gDozerOn && gDozerEvery > 0 && gDozerTimer >= gDozerEvery) go = true;
        if (!go && gDozerOn && gDozerEvery == 0 && gDozer.cooldown <= 0) {
            float sum = 0; int v = 0;
            for (int j = 0; j < c->n(); ++j) if (c->vis[j]) { sum += c->d[j]; ++v; }
            if (v && sum / v > (dozerMows() ? 0.8f : 0.5f) * maxDepth(*c)) go = true;
        }
        if (!go) return;
        gDozerRequested = false;
        gDozerTimer = 0;
        gDozer.active = true;
        gDozer.dir = gDozerNextDir;
        gDozerNextDir = -gDozerNextDir;
        gDozer.x = gDozer.dir > 0 ? c->r.left - 40 * S : c->r.right + 40 * S;
        gDozer.pile = 0;
        gDozer.dumped = false;
        gDozer.capH = c->h;
        return;
    }
    if (!c || c->h != gDozer.capH) { gDozer.active = false; gDozer.pile = 0; return; }

    int dir = gDozer.dir;
    float front0 = gDozer.x + dir * 16.5f * D;
    gDozer.x += dir * 75 * S * dt;
    float front = gDozer.x + dir * 16.5f * D;
    float rear = gDozer.x - dir * 13 * D;

    // сгребаем снег: всё, что под отвалом и корпусом
    float lo = std::min(rear, front), hi = std::max(rear, front);
    lo = std::min(lo, std::min(front0, front));
    hi = std::max(hi, std::max(front0, front));
    int j0 = std::max(0, (int)((lo - c->r.left) / CW));
    int j1 = std::min(c->n() - 1, (int)((hi - c->r.left) / CW));
    if (dozerMows()) {   // газонокосилка: стрижёт траву, цветы — в лепестки, обрезки летят
        bool cut = false;
        for (int j = j0; j <= j1; ++j)
            if (c->d[j] > 1.2f * S) { c->d[j] = 1.0f * S; cut = true; }
        for (size_t fi = 0; fi < c->flowers.size();) {
            float fx = c->r.left + c->flowers[fi].rx;
            if (fx >= lo && fx <= hi) popFlower(*c, fi); else ++fi;
        }
        c->decor.erase(std::remove_if(c->decor.begin(), c->decor.end(), [&](const Decor& d) {
            float x = c->r.left + d.rx; return x >= lo && x <= hi; }), c->decor.end());
        if (cut && gP.size() < kMaxParticles) {
            for (int k = 0; k < 2; ++k) {
                P p = makeP(T_BIT);
                p.col = (uint8_t)(17 + xr() % 2);
                p.x = rear; p.y = (float)c->r.top - 3 * S;
                p.vx = -dir * frange(40, 160) * S; p.vy = frange(-240, -90) * S;
                p.vrot = frange(-14, 14); p.life = 1.4f;
                gP.push_back(p);
            }
        }
    } else
    for (int j = j0; j <= j1; ++j) {
        gDozer.pile += c->d[j] * CW;
        c->d[j] = 0;
    }
    if (gSeason == SEA_AUTUMN)
        c->decor.erase(std::remove_if(c->decor.begin(), c->decor.end(), [&](const Decor& d) {
            float x = c->r.left + d.rx; return x >= lo && x <= hi; }), c->decor.end());
    // снеговики и снежки на пути — в сторону
    for (auto& b : gBalls) {
        if (b.dead || b.state != B_REST || b.belowId >= 0 || b.capH != c->h) continue;
        if ((dir > 0 && b.x > front - b.r && b.x < front + b.r) || (dir < 0 && b.x < front + b.r && b.x > front - b.r)) {
            b.state = B_FLY; b.capH = nullptr;
            b.vx = dir * frange(250, 420) * S; b.vy = frange(-380, -220) * S;
        }
    }
    float maxPile = PI * (15 * S) * (15 * S);
    if (gDozer.pile > maxPile) {   // куча слишком большая — сыплется через край
        float extra = gDozer.pile - maxPile;
        gDozer.pile = maxPile;
        int cnt = (int)std::min(6.0f, extra / (5 * S * S));
        for (int i = 0; i < cnt; ++i)
            spawnPileBit(front + dir * frange(4, 12) * S, c->r.top - frange(14, 22) * S, frange(1.2f, 2.6f) * S,
                         dir * frange(20, 90) * S, frange(-140, -60) * S);
    }
    // доехал до края
    bool past = dir > 0 ? front > c->r.right : front < c->r.left;
    if (past && !gDozer.dumped && !dozerMows()) {
        dumpPile(dir > 0 ? (float)c->r.right : (float)c->r.left, (float)c->r.top, dir);
        gDozer.dumped = true;
    }
    bool gone = dir > 0 ? rear > c->r.right + 10 * S : rear < c->r.left - 10 * S;
    if (gone) {
        gDozer.active = false;
        gDozer.cooldown = dozerMows() ? 120 : 45;
        gDozerTimer = 0;
        gDozer.pile = 0;
    }
    // дымок из трубы
    gDozer.puffT += dt;
    if (gDozer.puffT > 0.16f) {
        gDozer.puffT = 0;
        gPuffs.push_back({gDozer.x + dir * 4.7f * D, c->r.top - 18 * D, 1.6f * D, 0});
    }
}

static void drawDozer() {
    if (!gDozer.active) return;
    const float D = 1.25f * S;
    Cap* c = findCap(gDozer.capH);
    if (!c) return;
    int dir = gDozer.dir;
    float gx = gDozer.x - gVX;
    float gy = (float)(c->r.top - gVY);
    auto X = [&](float lx) { return gx + dir * lx * D; };
    auto Y = [&](float ly) { return gy + ly * D; };
    auto rect = [&](float lx0, float ly0, float lx1, float ly1, float R, float G, float B) {
        fillRect(X(lx0), Y(ly0), X(lx1), Y(ly1), R, G, B);
    };
    {   // за краем своего монитора не видно: на соседнем экране бульдозер не появляется
        MONITORINFO mi{sizeof(mi)};
        if (GetMonitorInfoW(MonitorFromRect(&c->r, MONITOR_DEFAULTTONEAREST), &mi)) {
            gClipX0 = mi.rcMonitor.left - gVX;
            gClipX1 = mi.rcMonitor.right - gVX;
        }
    }
    gClipY = (int)gy + 1;
    // дым
    for (auto& p : gPuffs)
        drawDisc(p.x - gVX, p.y - gVY, p.r, 205, 205, 210, 0.28f * (1.0f - p.age / 1.3f), 1.5f, 0);
    if (dozerMows()) {   // газонокосилка с водителем
        drawDisc(X(-7), Y(-4.6f), 4.6f * D, 38, 38, 42, 1, 1, 0);
        drawDisc(X(-7), Y(-4.6f), 1.7f * D, 160, 160, 165, 1, 1, 0);
        drawDisc(X(9), Y(-3.0f), 3.0f * D, 38, 38, 42, 1, 1, 0);
        drawDisc(X(9), Y(-3.0f), 1.1f * D, 160, 160, 165, 1, 1, 0);
        rect(-6, -3.4f, 11, -0.6f, 28, 92, 40);                 // дека с ножами
        rect(-3, -10, 13, -4.2f, 64, 176, 72);                  // корпус
        rect(-3, -10, 13, -9.0f, 120, 214, 120);                // блик
        rect(12, -9, 13.6f, -5, 30, 60, 30);                    // решётка
        rect(-10, -12.5f, -3, -9.5f, 30, 30, 32);               // сиденье
        rect(-11, -17, -9.4f, -10, 30, 30, 32);                 // спинка
        drawLine(X(3), Y(-10), X(0.5f), Y(-16), 0.6f * D, 40, 40, 44, 0.9f);
        drawLine(X(-1.2f), Y(-16.3f), X(2.4f), Y(-16.6f), 0.6f * D, 40, 40, 44, 0.9f);
        rect(-8.5f, -18.5f, -4.5f, -12, 66, 120, 210);          // водитель
        drawLine(X(-5), Y(-17), X(0.5f), Y(-16.2f), 0.7f * D, 66, 120, 210, 0.9f);
        drawDisc(X(-6.5f), Y(-21), 2.3f * D, 242, 204, 166, 1, 1, 0);
        rect(-9, -24, -4, -22, 220, 50, 50);                    // кепка
        rect(-4.5f, -23, -2.2f, -22.2f, 220, 50, 50);
        gClipY = INT_MAX; gClipX0 = INT_MIN; gClipX1 = INT_MAX;
        return;
    }
    bool autumn = gSeason == SEA_AUTUMN;
    // куча снега/листьев перед отвалом
    if (gDozer.pile > 1) {
        float pr = std::min(15.0f * S, std::sqrt(gDozer.pile / PI) * 1.25f);
        int saved = gClipY;
        gClipY = (int)gy;
        if (autumn) {
            drawDisc(X(16.5f) + dir * pr * 0.55f, gy, pr, 190, 100, 40, 1.0f, 1.0f, 0.25f);
            for (int i = 0; i < 7; ++i) {
                const RGB8& cc = kPal[i % 5];
                float a = i * 0.9f;
                drawLeaf(X(16.5f) + dir * pr * 0.55f + std::cos(a) * pr * 0.5f, gy - std::fabs(std::sin(a)) * pr * 0.6f,
                         7 * S, 4 * S, a, cc.r, cc.g, cc.b, 1, true);
            }
        } else drawDisc(X(16.5f) + dir * pr * 0.55f, gy, pr, 250, 252, 255, 1.0f, 1.0f, 0.2f);
        gClipY = saved;
    }
    float bR = autumn ? 226 : 238, bG = autumn ? 108 : 178, bB = autumn ? 34 : 22;
    // гусеница
    rect(-13.5f, -6.5f, 10.5f, 0, 45, 45, 50);
    rect(-13, -6.5f, 10, -5.5f, 75, 75, 80);
    for (float wx : {-10.0f, -4.5f, 1.0f, 6.5f}) drawDisc(X(wx), Y(-3.1f), 2.3f * D, 105, 105, 112, 1, 1, 0);
    for (float wx : {-10.0f, -4.5f, 1.0f, 6.5f}) drawDisc(X(wx), Y(-3.1f), 0.8f * D, 60, 60, 65, 1, 1, 0);
    // корпус
    rect(-12, -12.5f, 9, -6.5f, bR, bG, bB);
    rect(-12, -7.6f, 9, -6.5f, 196, 140, 14);
    rect(1, -11.5f, 9, -10.7f, 255, 214, 90);     // блик на капоте
    // кабина
    rect(-11, -22, -0.5f, -12.5f, bR, bG, bB);
    rect(-12, -23, 0.5f, -21.8f, 200, 145, 15);   // крыша
    rect(-9, -20.2f, -2.5f, -14, 160, 210, 240);  // стекло
    rect(-8.4f, -19.6f, -6.8f, -15, 215, 238, 252);
    // выхлопная труба
    rect(4, -18, 5.4f, -12.5f, 55, 55, 58);
    // рычаги и отвал
    rect(8.5f, -9.5f, 13.5f, -7.5f, 70, 70, 76);
    rect(13, -14.5f, 16.5f, 0.5f, 150, 156, 166);
    rect(15.6f, -14.5f, 16.5f, 0.5f, 105, 110, 120);
    rect(13, -14.5f, 16.5f, -13.7f, 190, 195, 205);
    // мигалка
    float blink = 0.5f + 0.5f * (float)std::sin(gTime * 9.0);
    drawDisc(X(-6), Y(-24.2f), 1.4f * D, 255, 120, 20, 0.6f + 0.4f * blink, 1, 0);
    drawDisc(X(-6), Y(-24.2f), 3.2f * D, 255, 150, 40, 0.18f * blink, 2.0f, 0);
    gClipY = INT_MAX; gClipX0 = INT_MIN; gClipX1 = INT_MAX;
}

// ================================================================ отрисовка кадра
static void drawCaps() {
    if (gSeason != SEA_WINTER) {
        for (size_t ii = gWins.size(); ii-- > 0;) {
            if (gCapPtr[ii]->noSnow) continue;
            if (gSeason == SEA_AUTUMN) drawLitterCap(*gCapPtr[ii]);
            else drawGrassCap(*gCapPtr[ii]);
        }
        return;
    }
    for (size_t ii = gWins.size(); ii-- > 0;) {
        Cap& c = *gCapPtr[ii];
        if (c.noSnow) continue;
        int n = c.n();
        int left = c.r.left - gVX;
        for (int j = 0; j < n; ++j) {
            if (!c.vis[j]) continue;
            float d0 = c.smoothD(j);
            float d1 = (j + 1 < n && c.vis[j + 1]) ? c.smoothD(j + 1) : d0;
            if (d0 < 0.2f && d1 < 0.2f) continue;
            float e0 = c.edgeY(j) - gVY;
            float e1 = (j + 1 < n) ? c.edgeY(j + 1) - gVY : e0;
            for (int px = 0; px < CW; ++px) {
                int X = left + j * CW + px;
                if (X < 0 || X >= gW) continue;
                float t = (px + 0.5f) / CW;
                float h = d0 * (1 - t) + d1 * t;
                if (h < 0.2f) continue;
                float edge = e0 * (1 - t) + e1 * t;      // край окна (с учётом скругления)
                float yTop = edge - h;
                int ys = (int)std::floor(yTop);
                int ye = (int)std::ceil(edge);
                for (int Y = ys; Y < ye; ++Y) {
                    if (Y < 0 || Y >= gH) continue;
                    float a = 1.0f;
                    if (Y == ys) a = 1.0f - (yTop - ys);
                    if (Y == ye - 1) a = std::min(a, edge - (float)Y);   // дробный низ на скруглении
                    if (a <= 0) continue;
                    float f = clampf((Y - yTop) / std::max(h, 1.0f), 0.0f, 1.0f);
                    float k = f * f;
                    blendPx(X, Y, 253 - 32 * k, 254 - 24 * k, 255 - 10 * k, a * 0.98f);
                }
                // лёгкая тень под сугробом на крае окна
                int sy = (int)std::floor(edge);
                if (h > 1.0f && sy >= 0 && sy < gH) blendPx(X, sy, 20, 30, 50, 0.12f);
            }
        }
    }
}

static bool ballVisible(const Ball& b) {
    if (b.state != B_REST) return true;
    const Ball* base = &b;
    for (int guard = 0; base->belowId >= 0 && guard < 20; ++guard) {
        const Ball* d = ballById(base->belowId);
        if (!d) break;
        base = d;
    }
    Cap* c = findCap(base->capH);
    if (!c) return true;
    int j = (int)(base->relX / CW);
    return j >= 0 && j < c->n() && c->vis[j];
}

struct Man { Ball* base; Ball* mid; Ball* top; };

static void drawBalls() {
    // найти снеговиков: стопка из 2–3 шаров, каждый следующий меньше
    std::vector<Man> men;
    for (auto& b : gBalls) {
        if (b.dead || b.state != B_REST || b.belowId >= 0) continue;
        Ball* a1 = ballAbove(b.id);
        if (!a1 || a1->r >= b.r * 0.97f) continue;
        Ball* a2 = ballAbove(a1->id);
        if (a2 && a2->r < a1->r * 0.97f && !ballAbove(a2->id)) men.push_back({&b, a1, a2});
        else if (!a2) men.push_back({&b, nullptr, a1});
    }

    // руки — за шарами
    for (auto& m : men) {
        if (!ballVisible(*m.base)) continue;
        Ball* body = m.mid ? m.mid : m.base;
        float cx = body->x - gVX, cy = body->y - gVY, r = body->r;
        float w = std::max(0.45f * S, r * 0.11f);
        drawLine(cx - r * 0.75f, cy - r * 0.1f, cx - r * 1.9f, cy - r * 0.75f, w, 95, 62, 35);
        drawLine(cx + r * 0.75f, cy - r * 0.1f, cx + r * 1.9f, cy - r * 0.65f, w, 95, 62, 35);
        drawLine(cx - r * 1.55f, cy - r * 0.55f, cx - r * 1.75f, cy - r * 1.05f, w * 0.8f, 95, 62, 35);
    }

    // лежащие шары: снизу вверх
    std::vector<Ball*> order;
    for (auto& b : gBalls) if (!b.dead && b.state == B_REST && ballVisible(b)) order.push_back(&b);
    std::sort(order.begin(), order.end(), [](Ball* a, Ball* b) { return a->y > b->y; });
    for (Ball* b : order)
        drawDisc(b->x - gVX, b->y - gVY, b->r, 250, 252, 255, 1.0f, 1.0f, 0.22f);

    // лица, пуговицы, шапки
    for (auto& m : men) {
        if (!ballVisible(*m.base)) continue;
        Ball* t = m.top;
        float cx = t->x - gVX, cy = t->y - gVY, r = t->r;
        float u = r / 3.0f;
        int f = m.base->face;
        drawDisc(cx - 1.05f * u + f * 0.4f * u, cy - 0.5f * u, std::max(0.5f * S, 0.55f * u), 25, 25, 35, 1, 1, 0);
        drawDisc(cx + 1.05f * u + f * 0.4f * u, cy - 0.5f * u, std::max(0.5f * S, 0.55f * u), 25, 25, 35, 1, 1, 0);
        drawLine(cx + f * 0.7f * u, cy + 0.45f * u, cx + f * 2.3f * u, cy + 0.65f * u, std::max(0.45f * S, 0.42f * u), 255, 130, 30, 0.9f);
        drawDisc(cx + f * 0.8f * u, cy + 0.45f * u, std::max(0.6f * S, 0.7f * u), 255, 130, 30, 1, 1, 0);
        {   // улыбка угольками: дуга уголками вверх (у маленьких — из трёх угольков)
            int n = r > 6 * S ? 2 : 1;
            float step = n == 2 ? 0.55f * u : 0.75f * u;
            for (int i = -n; i <= n; ++i) {
                float k = (float)i / n;   // -1..1
                drawDisc(cx + f * 0.3f * u + i * step, cy + (n == 2 ? 1.1f : 1.35f) * u + (1 - k * k) * 0.55f * u,
                         std::max(0.4f * S, 0.25f * u), 30, 30, 40, 1, 1, 0);
            }
        }
        Ball* body = m.mid ? m.mid : m.base;
        float br = body->r;
        float bs = std::max(0.45f * S, br * 0.11f);
        drawDisc(body->x - gVX, body->y - gVY - br * 0.35f, bs, 40, 40, 50, 1, 1, 0);
        drawDisc(body->x - gVX, body->y - gVY + br * 0.15f, bs, 40, 40, 50, 1, 1, 0);
        // шапка-ведёрко
        float hb = cy - r * 0.72f;
        fillRect(cx - r * 0.95f, hb - std::max(1.0f, r * 0.16f), cx + r * 0.95f, hb, 190, 35, 42);
        fillRect(cx - r * 0.62f, hb - r * 0.95f, cx + r * 0.62f, hb, 212, 48, 55);
        fillRect(cx - r * 0.62f, hb - r * 0.95f, cx - r * 0.35f, hb, 232, 92, 98);
    }

    // летящие и в руке
    for (auto& b : gBalls) {
        if (b.dead || b.state == B_REST) continue;
        drawDisc(b.x - gVX, b.y - gVY, b.r, 250, 252, 255, 1.0f, 1.0f, 0.22f);
    }
}

static void drawSplats() {
    for (auto& s : gSplats) {
        float fade = s.age < 5.0f ? 1.0f : clampf(1.0f - (s.age - 5.0f) / 4.0f, 0.0f, 1.0f);
        float cx = s.x - gVX, cy = s.y - gVY, r = s.r;
        // проход 0 — серая тень (видно на белом), проход 1 — снег
        for (int pass = 0; pass < 2; ++pass) {
            uint32_t seed = s.seed;
            auto rnd = [&]() { seed ^= seed << 13; seed ^= seed >> 17; seed ^= seed << 5; return (seed >> 8) * (1.0f / 16777216.0f); };
            float grow = pass == 0 ? 1.3f * S : 0.0f;
            float oy = pass == 0 ? 0.8f * S : 0.0f;
            float a = (pass == 0 ? 0.32f : 0.94f) * fade;
            float R = pass == 0 ? 120.0f : 246.0f, G = pass == 0 ? 132.0f : 249.0f, B = pass == 0 ? 150.0f : 255.0f;
            int drips = 2 + (int)(rnd() * 3);
            for (int i = 0; i < drips; ++i) {
                float ox = (rnd() * 1.4f - 0.7f) * r;
                float sp = 6 + rnd() * 10, lim = 0.8f + rnd() * 1.4f;
                float len = std::min(s.age * sp * S, r * lim);
                float w = r * (0.09f + rnd() * 0.07f);
                drawLine(cx + ox, cy + oy + r * 0.3f, cx + ox, cy + oy + r * 0.5f + len, w + grow * 0.6f, R, G, B, a * 0.8f);
                drawDisc(cx + ox, cy + oy + r * 0.5f + len, w * 1.35f + grow * 0.6f, R, G, B, a, 1, 0);
            }
            drawDisc(cx, cy + oy, r * 0.82f + grow, R, G, B, a, 1.2f, 0);
            int lobes = 7 + (int)(rnd() * 4);
            for (int i = 0; i < lobes; ++i) {
                float ang = (i + rnd() * 0.6f) * 2 * PI / lobes;
                float dist = r * (0.65f + rnd() * 0.5f);
                float lr = r * (0.22f + rnd() * 0.25f);
                drawDisc(cx + std::cos(ang) * dist, cy + oy + std::sin(ang) * dist, lr + grow, R, G, B, a, 1.0f, 0);
            }
            for (int i = 0; i < 9; ++i) {
                float ang = rnd() * 2 * PI;
                float dist = r * (1.3f + rnd() * 1.0f);
                float dr = std::max(0.7f * S, r * (0.05f + rnd() * 0.1f));
                drawDisc(cx + std::cos(ang) * dist, cy + oy + std::sin(ang) * dist, dr + grow * 0.5f, R, G, B, a, 1.0f, 0);
            }
            if (pass == 1) drawDisc(cx - r * 0.25f, cy - r * 0.25f, r * 0.35f, 255, 255, 255, a * 0.6f, 2.0f, 0);
        }
    }
}

static void drawParticles() {
    for (const P& p : gP) {
        if (p.type >= T_LEAF) { seasonDrawP(p); continue; }
        float x = p.x - gVX, y = p.y - gVY;
        if (p.clump)
            drawDisc(x, y, p.r, 248, 250, 255, 1.0f, 1.0f, 0.25f);
        else
            drawDisc(x, y, p.r, 255, 255, 255, p.a, p.r > 2.0f * S ? 1.6f : 1.0f, 0);
    }
}

static bool anySnow() {
    if (!gP.empty() || !gBalls.empty() || !gSplats.empty() || gDozer.active || !gPuffs.empty() || !gCritters.empty()) return true;
    for (auto& kv : gCaps) {
        if (!kv.second.decor.empty() || !kv.second.flowers.empty()) return true;
        for (float v : kv.second.d) if (v > 0.2f) return true;
    }
    return false;
}

// смена сезона: всё старое убираем, новое начнёт появляться само
static void applySeason(int sea) {
    if (sea == gSeason) {
        InterlockedExchange(&gWeatherSeasonSnapshot, sea);
        return;
    }
    gSeason = sea;
    InterlockedExchange(&gWeatherSeasonSnapshot, sea);
    gP.clear();
    gBalls.clear();
    gSplats.clear();
    gCritters.clear();
    gCaps.clear();
    gWinsDirty = true;
    gPuffs.clear();
    gDozer.active = false;
    gDozer.pile = 0;
    gHeldId = -1;
    gRaking = false;
    gRainLevel = 0;
    gRaining = false;
    gRainTimer = frange(20, 60);
}
static bool weatherSnowNow();
static int effectiveSeason() { return gSeasonMode >= 4 ? (weatherSnowNow() ? SEA_WINTER : autoSeason()) : gSeasonMode; }

// из движущегося — только питомец (погода выключена и всё уже улеглось)
static bool petOnlyScene() { return false; } // No desktop pet in the embedded edition.
static void tick() {
#ifdef SUGROB_PROF
    struct TickProf { LARGE_INTEGER t0; TickProf() { QueryPerformanceCounter(&t0); } ~TickProf() {
        LARGE_INTEGER t1; QueryPerformanceCounter(&t1); static double ms = 0; static int n = 0;
        ms += (t1.QuadPart - t0.QuadPart) * 1000.0 / gFreq.QuadPart;
        if (++n >= 150) { alogFwd("prof tick %.3f ms avg, pace %u ms, parts %zu", ms / n, gTickMs, gP.size()); ms = 0; n = 0; } } } _tp;
#endif
    LARGE_INTEGER now;
    QueryPerformanceCounter(&now);
    float dt = (float)((now.QuadPart - gLast.QuadPart) / (double)gFreq.QuadPart);
    gLast = now;
    dt = clampf(dt, 0.0f, 0.05f);
    gTime += dt;
    if (!gPix) return;

    // в полноэкранных играх и видео снег прячем (проверяем 4 раза в секунду)
    {
        static double fsT = 1;
        fsT += dt;
        if (fsT >= 0.25) {
            fsT = 0;
            gFullscreenNow = isFullscreenForeground();
            gHiddenFS = (gFullscreenNow && gHideFullscreen) || (gHideMaximized && isMaximizedForeground());
#ifdef SUGROB_PERFLOG
            gHiddenFS = gHiddenFS || gPerfHideSnow;
#endif
        }
    }
#ifdef SUGROB_MEASURE
    LARGE_INTEGER mc0, mc1; QueryPerformanceCounter(&mc0);
#endif
    GetCursorPos(&gCursor);
#ifdef SUGROB_MEASURE
    QueryPerformanceCounter(&mc1); gMeas.cur += measMs(mc0, mc1);
#endif
    if (gHiddenFS) {
        if (gDrewLast) {
            memset(gPix, 0, (size_t)gW * gH * 4);
            std::fill(gTilePrev.begin(), gTilePrev.end(), 0);
            std::fill(gTileBox.begin(), gTileBox.end(), kBoxEmpty);
            gFrameHash = 0;
            present();
            gDrewLast = false;
        }
        setPace(250);
        return;
    }
#ifdef SUGROB_PERFLOG
    ++gPerfFrames;
#endif

    {   // сезон по календарю проверяем раз в минуту
        static double seaT = 0;
        seaT += dt;
        if (seaT > 60 || effectiveSeason() != gSeason) {
            seaT = 0;
            int sea = effectiveSeason();
            if (sea != gSeason) { applySeason(sea); }
        }
    }
    gTopmostTimer += dt;
    if (gTopmostTimer > 2.0) {
        gTopmostTimer = 0;
        SetWindowPos(gOverlay, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
    }

    holidayUpdate(dt);
    // ничего не происходит — не тратим процессор
    if (!gSnowOn && !anySnow() && !gDozerRequested && !holidayBusy() && gBolts.empty() && !trailBusy()) {
        if (gDrewLast) {
            memset(gPix, 0, (size_t)gW * gH * 4);
            std::fill(gTilePrev.begin(), gTilePrev.end(), 0);
            std::fill(gTileBox.begin(), gTileBox.end(), kBoxEmpty);
            gFrameHash = 0;
            present();
            gDrewLast = false;
        }
        gCaps.clear();
        gWinsDirty = true;
        setPace(gCursorTrail ? 50 : 250);   // со следом за мышкой — почаще смотрим, не сдвинулась ли она
#ifdef SUGROB_MEASURE
        ++gMeas.frames; measReport();
#endif
        return;
    }

#ifdef SUGROB_MEASURE
    LARGE_INTEGER mq0; QueryPerformanceCounter(&mq0);
#endif
    gatherWindows(dt);
#ifdef SUGROB_MEASURE
    { LARGE_INTEGER g1; QueryPerformanceCounter(&g1); gMeas.gw += measMs(mq0, g1); }
#endif
    updateWeather(dt);
    spawnFlakes(dt);
    updateParticles(dt);
    updateCapsTime(dt);
    if (gSeason == SEA_WINTER) updateBalls(dt);
    updateDozer(dt);
    updateCritters(dt, gCursor);
    seasonRake();
    seasonBrush((float)dt);
    updateSky(dt);
    updateTrail(dt);

#ifdef SUGROB_DEBUG
    { static double acc = 0; acc += dt; if (acc > 3) { acc = 0; FILE* f = _wfopen(L"C:\\sugrob_dbg.txt", L"a");
      if (f) { fprintf(f, "t=%.1f wins=%zu parts=%zu balls=%zu splats=%zu dozer=%d x=%.0f pile=%.0f held=%d\n",
                       gTime, gWins.size(), gP.size(), gBalls.size(), gSplats.size(), gDozer.active, gDozer.x, gDozer.pile, gHeldId);
        for (size_t i = 0; i < gWins.size(); ++i) { Cap& c = *gCapPtr[i]; int v = 0; float mx = 0;
          for (int j = 0; j < c.n(); ++j) { v += c.vis[j]; mx = std::max(mx, c.d[j]); }
          wchar_t cls[64] = {0}; GetClassNameW(gWins[i].h, cls, 63);
          fprintf(f, "  %ls tb=%d r=%ld,%ld,%ld,%ld vis=%d/%d maxd=%.1f R=%.0f\n", cls, gWins[i].tb, c.r.left, c.r.top, c.r.right, c.r.bottom, v, c.n(), mx, c.roundR); }
        fclose(f); } } }
#endif

#ifdef SUGROB_PROF
    LARGE_INTEGER pA; QueryPerformanceCounter(&pA);
#endif
#ifdef SUGROB_MEASURE
    LARGE_INTEGER mq1; QueryPerformanceCounter(&mq1);
#endif
    clearDirtyTiles();
#ifdef SUGROB_MEASURE
    LARGE_INTEGER mq2; QueryPerformanceCounter(&mq2);
#endif
#ifdef SUGROB_PROF
    LARGE_INTEGER pB; QueryPerformanceCounter(&pB);
#endif
    drawCaps();
    holidayDrawOnWindows();
    drawBalls();
    drawDozer();
#ifdef SUGROB_SIMGPU
    const bool sprGpu = true;        // замер: частицы как будто на видеокарте (в буфер процессора не попадают)
#else
    const bool sprGpu = gGpuSprOn;   // падающие частицы рисует видеокарта отдельным слоем
#endif
    if (sprGpu) gpuParticlesBuild(); else drawParticles();
    drawCritters();
    drawTrail();
    drawSplats();
    drawSky();
    holidayDrawOver();
#ifdef SUGROB_PROF
    LARGE_INTEGER pC; QueryPerformanceCounter(&pC);
#endif
#ifdef SUGROB_GPUTEST
    { static double tt = 0; static bool done = false; tt += dt; if (!done && tt > 8) { done = true; gpuSelfTest(); } }
#endif
    // пока что-то падает, кадр точно меняется; сравниваем, только когда всё улеглось
    // (частицы на видеокарте в буфер не попадают — тогда сравнивать можно всегда)
#ifdef SUGROB_MEASURE
    LARGE_INTEGER mq3; QueryPerformanceCounter(&mq3);
    if (sprGpu) gMeas.bytesInst += gSprInst.size() * sizeof(gpu::SprInst);
#endif
#ifndef SUGROB_SIMGPU
    if (sprGpu && !gpu::sprFrame(gSprInst, gClipY)) { gpuFallback(); return; }
#endif
    bool changed = presentFrame(sprGpu ? true : gP.empty());
#ifndef SUGROB_SIMGPU
    if (sprGpu) { if (gpu::sprNeedsCommit()) gpu::commit(); if (!gSprInst.empty()) changed = true; }
#else
    if (!gSprInst.empty()) changed = true;
#endif
#ifdef SUGROB_MEASURE
    LARGE_INTEGER mq4; QueryPerformanceCounter(&mq4);
    gMeas.upd += measMs(mq0, mq1); gMeas.clr += measMs(mq1, mq2); gMeas.drw += measMs(mq2, mq3); gMeas.pre += measMs(mq3, mq4) - gMeasUlw;
    gMeasUlw = 0; gMeas.parts += (double)gP.size(); ++gMeas.frames;
    measReport();
#endif
#ifdef SUGROB_PROF
    { LARGE_INTEGER pD; QueryPerformanceCounter(&pD); static double a = 0, b = 0, c = 0, u = 0; static int n = 0;
      double f = 1000.0 / gFreq.QuadPart; u += (pA.QuadPart - now.QuadPart) * f; a += (pB.QuadPart - pA.QuadPart) * f; b += (pC.QuadPart - pB.QuadPart) * f; c += (pD.QuadPart - pC.QuadPart) * f;
      if (++n >= 150) { alogFwd("prof update %.2f clear %.2f draw %.2f present %.2f ms", u / n, a / n, b / n, c / n); u = a = b = c = 0; n = 0; } }
#endif
    gDrewLast = true;
    // ничего не меняется — проверяем окна реже, пока что-нибудь не сдвинется
    gStaticFrames = changed ? 0 : gStaticFrames + 1;
    if (gStaticFrames > 20) setPace(100); else applyActivePace();
}



// ---------------------------------------------------------------- embedded host helpers
static std::wstring gDataDir;
static std::wstring dataPath(const wchar_t* name) { return gDataDir + L"\\" + name; }

static void alog(const char* fmt, ...) {
    if (gDataDir.empty()) return;
    FILE* f = _wfopen(dataPath(L"weather_engine.log").c_str(), L"a");
    if (!f) return;
    SYSTEMTIME st{};
    GetLocalTime(&st);
    fprintf(f, "%02d:%02d:%02d ", st.wHour, st.wMinute, st.wSecond);
    va_list ap;
    va_start(ap, fmt);
    vfprintf(f, fmt, ap);
    va_end(ap);
    fputc('\n', f);
    fclose(f);
}
static void alogFwd(const char* fmt, ...) {
    char buffer[700]{};
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buffer, sizeof(buffer), fmt, ap);
    va_end(ap);
    alog("%s", buffer);
}

static const UINT WM_CC_WEATHER_SETTINGS = WM_APP + 90;
static const UINT WM_CC_WEATHER_ACTION   = WM_APP + 91;
static const UINT WM_CC_WEATHER_RESULT   = WM_APP + 92;

static HMODULE gWeatherModule = nullptr;
static HANDLE gWeatherThreadHandle = nullptr;
static HANDLE gWeatherStartEvent = nullptr;
static HANDLE gWeatherRequestHandle = nullptr;
static DWORD gWeatherThreadId = 0;
static volatile LONG gWeatherState = 0;      // 0 stopped, 1 starting, 2 running, -1 failed
static volatile LONG gWeatherBusy = 0;
static volatile LONG gWeatherShutdown = 0;
static std::wstring gWeatherDataPath;
static std::mutex gWeatherApiMutex;
static std::string gWeatherLastError;
static std::string gWeatherTextCache = "Укажи город";

static int gWCode = -1;
static double gWTemp = 0, gWWind = 0, gWDir = 0;
static DWORD gWTime = 0;
static bool gWGeoFail = false;
static int gSunRise = 390, gSunSet = 1110;

static std::string U8(const std::wstring& value) {
    if (value.empty()) return {};
    int size = WideCharToMultiByte(CP_UTF8, 0, value.c_str(), (int)value.size(), nullptr, 0, nullptr, nullptr);
    if (size <= 0) return {};
    std::string out((size_t)size, '\0');
    WideCharToMultiByte(CP_UTF8, 0, value.c_str(), (int)value.size(), out.data(), size, nullptr, nullptr);
    return out;
}
static std::wstring W16(const std::string& value) {
    if (value.empty()) return {};
    int size = MultiByteToWideChar(CP_UTF8, 0, value.data(), (int)value.size(), nullptr, 0);
    if (size <= 0) return {};
    std::wstring out((size_t)size, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, value.data(), (int)value.size(), out.data(), size);
    return out;
}
static std::string urlEncode(const std::string& value) {
    static const char* hex = "0123456789ABCDEF";
    std::string out;
    for (unsigned char c : value) {
        if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
            (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.' || c == '~') {
            out.push_back((char)c);
        } else {
            out.push_back('%'); out.push_back(hex[c >> 4]); out.push_back(hex[c & 15]);
        }
    }
    return out;
}
static bool httpsGet(const wchar_t* host, const std::wstring& path, std::string& body) {
    HINTERNET session = WinHttpOpen(L"ControlCenter-Weather/1.0",
        WINHTTP_ACCESS_TYPE_DEFAULT_PROXY, WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!session) return false;
    WinHttpSetTimeouts(session, 5000, 5000, 7000, 7000);
    HINTERNET connection = WinHttpConnect(session, host, INTERNET_DEFAULT_HTTPS_PORT, 0);
    if (!connection) { WinHttpCloseHandle(session); return false; }
    HINTERNET request = WinHttpOpenRequest(connection, L"GET", path.c_str(), nullptr,
        WINHTTP_NO_REFERER, WINHTTP_DEFAULT_ACCEPT_TYPES, WINHTTP_FLAG_SECURE);
    if (!request) { WinHttpCloseHandle(connection); WinHttpCloseHandle(session); return false; }
    BOOL ok = WinHttpSendRequest(request, WINHTTP_NO_ADDITIONAL_HEADERS, 0,
        WINHTTP_NO_REQUEST_DATA, 0, 0, 0) && WinHttpReceiveResponse(request, nullptr);
    DWORD status = 0, statusSize = sizeof(status);
    if (ok) ok = WinHttpQueryHeaders(request, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
        WINHTTP_HEADER_NAME_BY_INDEX, &status, &statusSize, WINHTTP_NO_HEADER_INDEX);
    if (!ok || status < 200 || status >= 300) {
        WinHttpCloseHandle(request); WinHttpCloseHandle(connection); WinHttpCloseHandle(session);
        return false;
    }
    body.clear();
    DWORD available = 0;
    while (WinHttpQueryDataAvailable(request, &available) && available > 0) {
        if (available > 4 * 1024 * 1024 || body.size() + available > 4 * 1024 * 1024) { ok = FALSE; break; }
        std::vector<char> chunk((size_t)available);
        DWORD read = 0;
        if (!WinHttpReadData(request, chunk.data(), available, &read)) { ok = FALSE; break; }
        if (!read) break;
        body.append(chunk.data(), read);
    }
    WinHttpCloseHandle(request); WinHttpCloseHandle(connection); WinHttpCloseHandle(session);
    return ok != FALSE;
}

static bool parseIsoMinute(const js::Value* value, int& out) {
    if (!value || value->type != js::Value::Str || value->s.size() < 16) return false;
    const std::string& s = value->s;
    if (s[11] < '0' || s[11] > '9' || s[14] < '0' || s[14] > '9') return false;
    int h = (s[11] - '0') * 10 + s[12] - '0';
    int m = (s[14] - '0') * 10 + s[15] - '0';
    if (h < 0 || h > 23 || m < 0 || m > 59) return false;
    out = h * 60 + m;
    return true;
}
struct WeatherRequest {
    std::wstring city;
    double lat = 0, lon = 0;
    bool geocode = false;
};
struct WeatherResult {
    std::wstring city;
    std::wstring requestedCity;
    double lat = 0, lon = 0, temp = 0, wind = 0, direction = 0;
    int code = -1, sunrise = -1, sunset = -1;
    bool geoFail = false, ok = false;
    std::string error;
};

static bool codeRain(int code) { return (code >= 51 && code <= 67) || (code >= 80 && code <= 82) || code >= 95; }
static bool codeSnow(int code) { return (code >= 71 && code <= 77) || code == 85 || code == 86; }
static bool weatherFresh() { return gWeatherOn && gWCode >= 0 && (DWORD)(GetTickCount() - gWTime) < 3u * 3600u * 1000u; }
static int weatherRainState() { return weatherFresh() ? (codeRain(gWCode) ? 1 : 0) : -1; }
static bool weatherThunderNow() { return weatherFresh() && gWCode >= 95; }
static bool weatherSnowNow() { return weatherFresh() && codeSnow(gWCode); }
static float weatherWindX() {
    if (!weatherFresh()) return 0;
    float speed = (float)std::min(gWWind, 70.0);
    float gust = 0.75f + 0.25f * (float)std::sin(gTime * 0.37) + 0.15f * (float)std::sin(gTime * 1.3);
    return -(float)std::sin(gWDir * 3.14159265 / 180.0) * speed * 1.5f * S * gust;
}
static std::string weatherText() {
    std::lock_guard<std::mutex> lock(gWeatherApiMutex);
    return gWeatherTextCache;
}
static void setWeatherText(const std::string& value, const std::string& error = "") {
    std::lock_guard<std::mutex> lock(gWeatherApiMutex);
    gWeatherTextCache = value;
    gWeatherLastError = error;
}
static DWORD WINAPI weatherRequestThread(LPVOID raw) {
    std::unique_ptr<WeatherRequest> request((WeatherRequest*)raw);
    std::unique_ptr<WeatherResult> result(new WeatherResult());
    result->city = request->city;
    result->requestedCity = request->city;
    result->lat = request->lat;
    result->lon = request->lon;

    std::string body;
    if (request->geocode) {
        std::wstring path = L"/v1/search?count=1&format=json&language=";
        path += gLang ? L"en" : L"ru";
        std::wstring geocodeCity = request->city;
        const size_t suffixPos = geocodeCity.find_first_of(L",;");
        if (suffixPos != std::wstring::npos) geocodeCity.resize(suffixPos);
        const size_t firstChar = geocodeCity.find_first_not_of(L" \t");
        const size_t lastChar = geocodeCity.find_last_not_of(L" \t");
        if (firstChar != std::wstring::npos && lastChar != std::wstring::npos)
            geocodeCity = geocodeCity.substr(firstChar, lastChar - firstChar + 1);
        if (geocodeCity.empty()) geocodeCity = request->city;
        path += L"&name=" + W16(urlEncode(U8(geocodeCity)));
        bool found = false;
        if (httpsGet(L"geocoding-api.open-meteo.com", path, body)) {
            bool parsed = false;
            js::Value root = js::parse(body, &parsed);
            const js::Value* rows = root.get("results");
            if (parsed && rows && rows->type == js::Value::Arr && !rows->a.empty()) {
                const js::Value& first = rows->a[0];
                result->lat = first.num("latitude", 0);
                result->lon = first.num("longitude", 0);
                std::string normalized = first.str("name", U8(result->city));
                result->city = W16(normalized);
                found = result->lat != 0 || result->lon != 0;
            }
        }
        if (!found) {
            result->geoFail = true;
            result->error = "City not found or geocoding service unavailable";
        }
    }

    if (!result->geoFail && InterlockedCompareExchange(&gWeatherShutdown, 0, 0) == 0) {
        wchar_t path[640]{};
        swprintf(path, 640,
            L"/v1/forecast?latitude=%.5f&longitude=%.5f&current=temperature_2m,weather_code,wind_speed_10m,wind_direction_10m&daily=sunrise,sunset&forecast_days=1&timezone=auto",
            result->lat, result->lon);
        body.clear();
        if (httpsGet(L"api.open-meteo.com", path, body)) {
            bool parsed = false;
            js::Value root = js::parse(body, &parsed);
            const js::Value* current = root.get("current");
            if (parsed && current && current->type == js::Value::Obj) {
                result->temp = current->num("temperature_2m", 0);
                result->code = (int)current->num("weather_code", -1);
                result->wind = current->num("wind_speed_10m", 0);
                result->direction = current->num("wind_direction_10m", 0);
                if (const js::Value* daily = root.get("daily")) {
                    if (daily->type == js::Value::Obj) {
                        if (const js::Value* arr = daily->get("sunrise"); arr && arr->type == js::Value::Arr && !arr->a.empty()) parseIsoMinute(&arr->a[0], result->sunrise);
                        if (const js::Value* arr = daily->get("sunset"); arr && arr->type == js::Value::Arr && !arr->a.empty()) parseIsoMinute(&arr->a[0], result->sunset);
                    }
                }
                result->ok = result->code >= 0;
                if (!result->ok) result->error = "Forecast data is incomplete";
            } else result->error = "Forecast JSON could not be parsed";
        } else result->error = "Open-Meteo request failed";
    }

    HWND target = gMsgWnd;
    if (target && IsWindow(target) && InterlockedCompareExchange(&gWeatherShutdown, 0, 0) == 0) {
        WeatherResult* transfer = result.release();
        if (!PostMessageW(target, WM_CC_WEATHER_RESULT, 0, (LPARAM)transfer)) delete transfer;
    }
    InterlockedExchange(&gWeatherBusy, 0);
    return 0;
}
static void weatherRequest(bool geocode) {
    if (!gWeatherOn || gWeatherCity.empty() || InterlockedCompareExchange(&gWeatherShutdown, 0, 0) != 0) return;
    if (InterlockedCompareExchange(&gWeatherBusy, 1, 0) != 0) return;
    WeatherRequest* request = new WeatherRequest();
    request->city = gWeatherCity;
    request->lat = gLat; request->lon = gLon; request->geocode = geocode || (gLat == 0 && gLon == 0);
    if (gWeatherRequestHandle) {
        WaitForSingleObject(gWeatherRequestHandle, 0);
        CloseHandle(gWeatherRequestHandle);
        gWeatherRequestHandle = nullptr;
    }
    gWeatherRequestHandle = CreateThread(nullptr, 0, weatherRequestThread, request, 0, nullptr);
    if (!gWeatherRequestHandle) {
        delete request;
        InterlockedExchange(&gWeatherBusy, 0);
        setWeatherText("Не удалось запустить запрос погоды.", "CreateThread failed");
    }
}
static void applyWeatherResult(WeatherResult* result) {
    std::unique_ptr<WeatherResult> hold(result);
    if (!result) return;
    // Compare the original query, not the geocoder-normalized display name.
    if (result->requestedCity != gWeatherCity) return; // stale request: city was changed meanwhile
    if (result->geoFail) {
        gWGeoFail = true; gWCode = -1; gWTime = 0;
        setWeatherText(gLang ? "City not found" : "Город не найден", result->error);
        return;
    }
    if (!result->ok) {
        setWeatherText(gLang ? "Weather unavailable" : "Не удалось получить погоду.", result->error);
        return;
    }
    gWGeoFail = false;
    gWeatherCity = result->city;
    gLat = result->lat; gLon = result->lon;
    gWCode = result->code; gWTemp = result->temp;
    gWWind = result->wind; gWDir = result->direction;
    gWTime = GetTickCount();
    if (result->sunrise >= 0) gSunRise = result->sunrise;
    if (result->sunset >= 0) gSunSet = result->sunset;
    const char* condition = "cloudy";
    int c = gWCode;
    if (c == 0) condition = gLang ? "clear" : "ясно";
    else if (c <= 3) condition = gLang ? "cloudy" : "облачно";
    else if (c == 45 || c == 48) condition = gLang ? "fog" : "туман";
    else if (c <= 57) condition = gLang ? "drizzle" : "морось";
    else if (c <= 67) condition = gLang ? "rain" : "дождь";
    else if (c <= 77) condition = gLang ? "snow" : "снег";
    else if (c <= 82) condition = gLang ? "showers" : "ливень";
    else if (c <= 86) condition = gLang ? "snow showers" : "снегопад";
    else condition = gLang ? "thunderstorm" : "гроза";
    char text[240]{};
    if (gWWind >= 1) {
        snprintf(text, sizeof(text), "%s: %+.0f°, %s, %s %.0f %s", U8(gWeatherCity).c_str(), gWTemp, condition,
            gLang ? "wind" : "ветер", gWWind, gLang ? "km/h" : "км/ч");
    } else snprintf(text, sizeof(text), "%s: %+.0f°, %s", U8(gWeatherCity).c_str(), gWTemp, condition);
    setWeatherText(text);
    int season = effectiveSeason();
    if (season != gSeason) applySeason(season);
}

static int clampInt(double value, int low, int high, int fallback) {
    if (!std::isfinite(value)) return fallback;
    return std::max(low, std::min(high, (int)value));
}
static void applySettingsOnEngineThread(const std::string& payload) {
    bool parsed = false;
    js::Value cfg = js::parse(payload, &parsed);
    if (!parsed || cfg.type != js::Value::Obj) {
        setWeatherText("Ошибка настроек Weather.", "Invalid settings JSON");
        return;
    }
    const int oldSeasonMode = gSeasonMode;
    const std::wstring oldCity = gWeatherCity;

    gSnowOn = cfg.boolean("effects", gSnowOn);
    const bool grassWasOn = gGrassOn;
    gGrassOn = cfg.boolean("grass", gGrassOn);
    if (grassWasOn && !gGrassOn) {
        // Remove existing grass and flowers immediately. Petals/fluff live in decor
        // and are deliberately preserved when the grass option is disabled.
        for (auto& entry : gCaps) {
            Cap& cap = entry.second;
            std::fill(cap.d.begin(), cap.d.end(), 0.0f);
            cap.flowers.clear();
            cap.flowerT = 0.0f;
        }
    }
    gSeasonMode = clampInt(cfg.num("seasonMode", gSeasonMode), 0, 4, gSeasonMode);
    gIntensityPct = clampInt(cfg.num("intensity", gIntensityPct), 0, 100, gIntensityPct);
    gWindPct = clampInt(cfg.num("windPower", gWindPct), 0, 100, gWindPct);
    gWindAngle = clampInt(cfg.num("windAngle", gWindAngle), 0, 359, gWindAngle);
    gRainMode = clampInt(cfg.num("rain", gRainMode), 0, 2, gRainMode);
    gInteract = cfg.boolean("interact", gInteract);
    gCapsOn = cfg.boolean("caps", gCapsOn);
    gCapsTaskbar = cfg.boolean("capsTaskbar", gCapsTaskbar);
    gMenOn = cfg.boolean("snowmen", gMenOn);
    gDozerOn = cfg.boolean("dozer", gDozerOn);
    gDozerEvery = clampInt(cfg.num("dozerEvery", gDozerEvery), 0, 86400, gDozerEvery);
    gCrittersOn = cfg.boolean("critters", gCrittersOn);
    gFireflyMode = clampInt(cfg.num("fireflies", gFireflyMode), 0, 2, gFireflyMode);
    gHideFullscreen = cfg.boolean("hideFullscreen", gHideFullscreen);
    gHideMaximized = cfg.boolean("hideMaximized", gHideMaximized);
    gHolidayMode = clampInt(cfg.num("holiday", gHolidayMode), 0, 10, gHolidayMode);
    gCountdownOn = cfg.boolean("countdown", gCountdownOn);
    gLang = clampInt(cfg.num("lang", gLang), 0, 1, gLang);
    gFps = clampInt(cfg.num("fps", gFps), 0, 60, gFps);
    gLightMode = cfg.boolean("light", gLightMode);
    gBatteryMode = clampInt(cfg.num("battery", gBatteryMode), 0, 2, gBatteryMode);

    const js::Value* custom = cfg.get("customHoliday");
    if (custom && custom->type == js::Value::Obj) {
        gCustDay = clampInt(custom->num("day", gCustDay), 0, 31, gCustDay);
        gCustMon = clampInt(custom->num("month", gCustMon), 0, 12, gCustMon);
        gCustFx = clampInt(custom->num("fx", gCustFx), 0, 3, gCustFx);
        std::string label = custom->str("text", U8(gCustText));
        if (label.size() > 160) label.resize(160);
        gCustText = W16(label);
    }

    int trail = clampInt(cfg.num("cursorTrail", gCursorTrail), 0, 4, gCursorTrail);
    bool seasonalMarker = cfg.boolean("cursorSeason", gCursorSeason);
    gCursorSeason = seasonalMarker;
    gTrailDensity = trail > 0 ? trail : 1;
    // The seasonal marker selects the seasonal trail; otherwise preserve the selected trail mode.
    gCursorTrail = seasonalMarker ? 1 : trail;
    int markerSize = clampInt(cfg.num("cursorSize", 1), 1, 15, 1);
    gCursorPx = 24 + markerSize * 2;
    gCursorMarkerScale = 0.78f + markerSize * 0.04f;

    std::wstring city = W16(cfg.str("weatherCity", U8(gWeatherCity)));
    gWeatherCity = city;
    gWeatherOn = !gWeatherCity.empty();
    if (oldCity != gWeatherCity) {
        gLat = 0; gLon = 0; gWCode = -1; gWTime = 0; gWGeoFail = false;
        setWeatherText(gLang ? "Looking up weather..." : "Получение прогноза…");
        weatherRequest(true);
    } else if (gWeatherOn && !weatherFresh()) {
        if (gWCode < 0) setWeatherText(gLang ? "Looking up weather..." : "Получение прогноза…");
        weatherRequest(gLat == 0 && gLon == 0);
    } else if (!gWeatherOn) {
        setWeatherText(gLang ? "Set a city in Helper" : "Укажи город в настройках Helper");
    }

    int season = effectiveSeason();
    if (gSeasonMode != oldSeasonMode || season != gSeason) {
        applySeason(season);
        gHolChk = 99;
    }
    gWinsDirty = true;
    gDrewLast = true;  // redraw immediately after visual settings change
    setHook(gInteract);
    applyActivePace();
}
static void performWeatherAction(WPARAM action) {
    switch ((int)action) {
    case 1: // toggle effects
        gSnowOn = !gSnowOn;
        break;
    case 2: // next season
        gSeasonMode = (gSeason + 1) % 4;
        applySeason(gSeasonMode);
        break;
    case 3: // shake deposits from windows
        for (auto& entry : gCaps) shakeAll(entry.second);
        break;
    case 4: // summon cleaner
        gDozerRequested = true; gDozer.cooldown = 0; gDozerOn = true;
        break;
    case 5: // fireworks
        gFwManual = 25; gFwNext = 0;
        break;
    default: break;
    }
    gWinsDirty = true;
}
static void overlayRebuild();
static LRESULT CALLBACK WeatherMessageProc(HWND hwnd, UINT message, WPARAM wp, LPARAM lp) {
    switch (message) {
    case WM_TIMER:
        if (wp == 1) tick();
        else if (wp == 8) weatherRequest(false);
        else if (wp == 21) KillTimer(hwnd, 21);
        return 0;
    case WM_FASTTICK:
        if (InterlockedExchange(&gTickPending, 0) || gPaceThread) tick();
        return 0;
    case WM_CC_WEATHER_SETTINGS: {
        std::unique_ptr<std::string> settings((std::string*)lp);
        if (settings) applySettingsOnEngineThread(*settings);
        return 0;
    }
    case WM_CC_WEATHER_ACTION:
        performWeatherAction(wp);
        return 0;
    case WM_CC_WEATHER_RESULT:
        applyWeatherResult((WeatherResult*)lp);
        return 0;
    case WM_DISPLAYCHANGE:
    case WM_SETTINGCHANGE:
        virtualArea();
        gMons.clear(); EnumDisplayMonitors(nullptr, nullptr, MonEnum, 0);
        overlayRebuild();
        return 0;
    case WM_CLOSE:
        DestroyWindow(hwnd);
        return 0;
    case WM_DESTROY:
        KillTimer(hwnd, 1); KillTimer(hwnd, 8); KillTimer(hwnd, 21);
        stopFastPace();
        setHook(false);
        winsHook(false);
        gpu::shutdown();
        if (gOverlay) { DestroyWindow(gOverlay); gOverlay = nullptr; }
        freeBuffer();
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(hwnd, message, wp, lp);
}
static LRESULT CALLBACK WeatherOverlayProc(HWND hwnd, UINT message, WPARAM wp, LPARAM lp) {
    if (message == WM_NCHITTEST) return HTTRANSPARENT;
    if (message == WM_MOUSEACTIVATE) return MA_NOACTIVATE;
    return DefWindowProcW(hwnd, message, wp, lp);
}
static bool registerClass(const wchar_t* name, WNDPROC proc) {
    WNDCLASSEXW existing{}; existing.cbSize = sizeof(existing);
    if (GetClassInfoExW(gInst, name, &existing)) return true;
    WNDCLASSEXW wc{}; wc.cbSize = sizeof(wc); wc.lpfnWndProc = proc;
    wc.hInstance = gInst; wc.lpszClassName = name; wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    return RegisterClassExW(&wc) != 0 || GetLastError() == ERROR_CLASS_ALREADY_EXISTS;
}
static HWND makeWeatherOverlay(bool gpuStyle) {
    DWORD ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW |
        WS_EX_NOACTIVATE | (gpuStyle ? 0x00200000 /* WS_EX_NOREDIRECTIONBITMAP */ : 0);
    HWND hwnd = CreateWindowExW(ex, L"CCWeatherOverlay", L"", WS_POPUP, gVX, gVY,
        std::max(1, gW), std::max(1, gH), nullptr, nullptr, gInst, nullptr);
    if (hwnd && gpuStyle) SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA);
    return hwnd;
}
static DWORD WINAPI HitThread(LPVOID raw) {
    POINT pt = *(POINT*)raw;
    return WindowFromPoint(pt) == gOverlay ? 1 : 0;
}
static bool overlayClickThrough() {
    POINT pt{gMons.empty() ? 200 : (gMons[0].left + gMons[0].right) / 2,
             gMons.empty() ? 200 : (gMons[0].top + gMons[0].bottom) / 2};
    HANDLE thread = CreateThread(nullptr, 0, HitThread, &pt, 0, nullptr);
    if (!thread) return true;
    WaitForSingleObject(thread, 2000);
    DWORD code = 0; GetExitCodeThread(thread, &code); CloseHandle(thread);
    return code == 0;
}
static void createOverlayWindow() {
    gpu::shutdown();
    if (gOverlay) { DestroyWindow(gOverlay); gOverlay = nullptr; }
    if (gGpuWanted) {
        gOverlay = makeWeatherOverlay(true);
        if (gOverlay && gpu::init(gOverlay, std::max(1, gW), std::max(1, gH))) {
            ShowWindow(gOverlay, SW_SHOWNOACTIVATE);
            alogFwd("build: grass toggle supported (features=1)");
            if (overlayClickThrough()) {
                sprAtlasBuild();
                if (gpu::sprInit(gSprAtlas.data())) alogFwd("render: DirectComposition + GPU particles (%s)", gpu::sprKind());
                else alogFwd("render: DirectComposition, particles on CPU (%s)", gGpuWhy.c_str());
                return;
            }
            gGpuWhy = "overlay window is not click-through";
        }
        alogFwd("render: GPU unavailable (%s), using CPU", gGpuWhy.c_str());
        gpu::shutdown();
        if (gOverlay) DestroyWindow(gOverlay);
        gOverlay = nullptr;
    }
    gOverlay = makeWeatherOverlay(false);
    if (gOverlay) ShowWindow(gOverlay, SW_SHOWNOACTIVATE);
}
static void overlayRebuild() {
    createOverlayWindow();
    setupScreen();
    present();
}
static void gpuFallback() {
    alogFwd("render: GPU rendering failed; switching to CPU fallback");
    gGpuWanted = false;
    overlayRebuild();
    gGpuWanted = true;
}
static void gpuSetWanted(bool enabled) {
    if (enabled == gGpuWanted && enabled == gGpuOn) return;
    gGpuWanted = enabled;
    overlayRebuild();
}

static DWORD windowsBuild() {
    typedef LONG (WINAPI *RtlGetVersionFn)(OSVERSIONINFOW*);
    auto fn = (RtlGetVersionFn)(void*)GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "RtlGetVersion");
    OSVERSIONINFOW version{}; version.dwOSVersionInfoSize = sizeof(version);
    if (fn && fn(&version) == 0) return version.dwBuildNumber;
    return 0;
}
static DWORD WINAPI WeatherEngineThread(LPVOID) {
    CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    gInst = (HINSTANCE)gWeatherModule;
    gDataDir = gWeatherDataPath;
    CreateDirectoryW(gDataDir.c_str(), nullptr);
    InterlockedExchange(&gWeatherShutdown, 0);

    // Start with the interface defaults. Persistent settings are sent immediately by the host.
    gSnowOn = true; gSeasonMode = 4; gSeason = 0;
    gIntensityPct = 50; gWindPct = 0; gWindAngle = 0; gRainMode = 1;
    gCrittersOn = true; gFireflyMode = 1; gMenOn = true;
    gCapsOn = true; gCapsTaskbar = true; gGrassOn = true; gInteract = true;
    gDozerOn = true; gDozerEvery = 0; gHideFullscreen = true; gHideMaximized = false;
    gHolidayMode = 1; gCountdownOn = true;
    gFps = 30; gLightMode = false; gBatteryMode = 0;
    gCursorTrail = 0; gTrailDensity = 1; gCursorPx = 32; gCursorMarkerScale = 1.0f;
    gWeatherOn = false; gWeatherCity.clear(); gLat = gLon = 0; gWCode = -1; gWTime = 0;
    gGpuWanted = true;
    gPaceThread = nullptr; gTickMs = 0; gTime = 0; gTopmostTimer = 0;
    gDrewLast = false; gWinsDirty = true;
    gRs ^= GetTickCount() * 2654435761u; if (!gRs) gRs = 1;

    if (!registerClass(L"CCWeatherMessage", WeatherMessageProc) ||
        !registerClass(L"CCWeatherOverlay", WeatherOverlayProc)) {
        setWeatherText("Не удалось зарегистрировать окна Weather.", "RegisterClassExW failed");
        InterlockedExchange(&gWeatherState, -1);
        if (gWeatherStartEvent) SetEvent(gWeatherStartEvent);
        CoUninitialize();
        return 1;
    }

    gMsgWnd = CreateWindowExW(WS_EX_TOOLWINDOW, L"CCWeatherMessage", L"", WS_POPUP,
        0, 0, 0, 0, nullptr, nullptr, gInst, nullptr);
    if (!gMsgWnd) {
        setWeatherText("Не удалось создать служебное окно Weather.", "CreateWindowExW message window failed");
        InterlockedExchange(&gWeatherState, -1);
        if (gWeatherStartEvent) SetEvent(gWeatherStartEvent);
        CoUninitialize();
        return 2;
    }

    virtualArea();
    gMons.clear(); EnumDisplayMonitors(nullptr, nullptr, MonEnum, 0);
    gCornerR = windowsBuild() >= 22000 ? 8.0f : 0.0f;
    createOverlayWindow();
    if (!gOverlay) {
        setWeatherText("Не удалось создать прозрачное окно эффектов.", "CreateWindowExW overlay failed");
        DestroyWindow(gMsgWnd); gMsgWnd = nullptr;
        InterlockedExchange(&gWeatherState, -1);
        if (gWeatherStartEvent) SetEvent(gWeatherStartEvent);
        CoUninitialize();
        return 3;
    }
    setupScreen();
    if (!gPix) {
        setWeatherText("Не удалось подготовить поверхность отрисовки.", "CreateDIBSection failed");
        DestroyWindow(gMsgWnd); gMsgWnd = nullptr;
        InterlockedExchange(&gWeatherState, -1);
        if (gWeatherStartEvent) SetEvent(gWeatherStartEvent);
        CoUninitialize();
        return 4;
    }
    present();
    QueryPerformanceFrequency(&gFreq);
    QueryPerformanceCounter(&gLast);
    updateMonitorHz();
    gSeason = effectiveSeason();
    InterlockedExchange(&gWeatherSeasonSnapshot, gSeason);
    setHook(gInteract);
    applyActivePace();
    SetTimer(gMsgWnd, 8, 30 * 60 * 1000, nullptr);

    InterlockedExchange(&gWeatherState, 2);
    setWeatherText("Weather запущен. Укажи город в настройках Helper.");
    if (gWeatherStartEvent) SetEvent(gWeatherStartEvent);

    MSG msg{};
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }

    InterlockedExchange(&gWeatherShutdown, 1);
    stopFastPace();
    setHook(false);
    winsHook(false);
    if (gOverlay) { DestroyWindow(gOverlay); gOverlay = nullptr; }
    gpu::shutdown();
    freeBuffer();
    gMsgWnd = nullptr;
    if (gWeatherRequestHandle) {
        WaitForSingleObject(gWeatherRequestHandle, 9000);
        CloseHandle(gWeatherRequestHandle);
        gWeatherRequestHandle = nullptr;
    }
    InterlockedExchange(&gWeatherBusy, 0);
    InterlockedExchange(&gWeatherState, 0);
    CoUninitialize();
    return 0;
}

extern "C" __declspec(dllexport) int __cdecl Weather_Start(const wchar_t* dataDir) {
    LONG state = InterlockedCompareExchange(&gWeatherState, 0, 0);
    if (state == 2) return 1;
    if (state == 1) {
        if (gWeatherStartEvent) WaitForSingleObject(gWeatherStartEvent, 12000);
        return InterlockedCompareExchange(&gWeatherState, 0, 0) == 2 ? 1 : 0;
    }
    if ((state == -1 || state == 0) && gWeatherThreadHandle) {
        DWORD recovered = WaitForSingleObject(gWeatherThreadHandle, 2000);
        if (recovered != WAIT_OBJECT_0) {
            setWeatherText("Предыдущий поток Weather ещё не завершился. Повторный запуск заблокирован.", "Previous Weather thread did not exit");
            return 0;
        }
        CloseHandle(gWeatherThreadHandle);
        gWeatherThreadHandle = nullptr;
        gWeatherThreadId = 0;
    }
    gWeatherDataPath = dataDir ? dataDir : L".";
    CreateDirectoryW(gWeatherDataPath.c_str(), nullptr);
    if (gWeatherStartEvent) { CloseHandle(gWeatherStartEvent); gWeatherStartEvent = nullptr; }
    gWeatherStartEvent = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    if (!gWeatherStartEvent) return 0;
    InterlockedExchange(&gWeatherState, 1);
    InterlockedExchange(&gWeatherShutdown, 0);
    gWeatherThreadHandle = CreateThread(nullptr, 0, WeatherEngineThread, nullptr, 0, &gWeatherThreadId);
    if (!gWeatherThreadHandle) {
        InterlockedExchange(&gWeatherState, -1);
        setWeatherText("Не удалось создать поток Weather.", "CreateThread failed");
        SetEvent(gWeatherStartEvent);
        return 0;
    }
    DWORD waited = WaitForSingleObject(gWeatherStartEvent, 12000);
    if (waited != WAIT_OBJECT_0 || InterlockedCompareExchange(&gWeatherState, 0, 0) != 2) return 0;
    return 1;
}
extern "C" __declspec(dllexport) void __cdecl Weather_Stop() {
    LONG state = InterlockedCompareExchange(&gWeatherState, 0, 0);
    if (state != 0) {
        InterlockedExchange(&gWeatherShutdown, 1);
        HWND window = gMsgWnd;
        if (window && IsWindow(window)) PostMessageW(window, WM_CLOSE, 0, 0);
        else if (gWeatherThreadId) PostThreadMessageW(gWeatherThreadId, WM_QUIT, 0, 0);
    }
    // Also join a worker whose state reached zero just before its thread returned.
    if (gWeatherThreadHandle) {
        DWORD stopped = WaitForSingleObject(gWeatherThreadHandle, 15000);
        if (stopped != WAIT_OBJECT_0) {
            // Do not unload the DLL or pretend that the module has stopped while
            // its worker thread may still be executing native code.
            setWeatherText("Weather не подтвердил остановку за 15 секунд. Движок оставлен загруженным для безопасного повторного завершения.", "Weather worker stop timed out");
            InterlockedExchange(&gWeatherState, -1);
            return;
        }
        CloseHandle(gWeatherThreadHandle);
        gWeatherThreadHandle = nullptr;
    }
    if (gWeatherStartEvent) { CloseHandle(gWeatherStartEvent); gWeatherStartEvent = nullptr; }
    gWeatherThreadId = 0;
    InterlockedExchange(&gWeatherState, 0);
}
extern "C" __declspec(dllexport) int __cdecl Weather_ApplyJson(const char* json, int length) {
    if (!json || length <= 0 || length > 65536) return 0;
    HWND window = gMsgWnd;
    if (!window || !IsWindow(window) || InterlockedCompareExchange(&gWeatherState, 0, 0) != 2) return 0;
    std::string* copy = new std::string(json, json + length);
    if (!PostMessageW(window, WM_CC_WEATHER_SETTINGS, 0, (LPARAM)copy)) { delete copy; return 0; }
    return 1;
}
extern "C" __declspec(dllexport) int __cdecl Weather_Action(const char* action) {
    if (!action) return 0;
    WPARAM id = 0;
    if (strcmp(action, "toggle") == 0) id = 1;
    else if (strcmp(action, "nextSeason") == 0) id = 2;
    else if (strcmp(action, "shake") == 0) id = 3;
    else if (strcmp(action, "dozer") == 0) id = 4;
    else if (strcmp(action, "fireworks") == 0) id = 5;
    else return 0;
    HWND window = gMsgWnd;
    return window && IsWindow(window) && PostMessageW(window, WM_CC_WEATHER_ACTION, id, 0) ? 1 : 0;
}
extern "C" __declspec(dllexport) int __cdecl Weather_GetStatus() {
    return (int)InterlockedCompareExchange(&gWeatherState, 0, 0);
}
extern "C" __declspec(dllexport) int __cdecl Weather_GetSeason() {
    return (int)InterlockedCompareExchange(&gWeatherSeasonSnapshot, 0, 0);
}
// Маркер возможностей сборки. Центр управления по нему понимает, что загружена свежая DLL.
// bit 0 — переключатель «Трава весной и летом» (настройка "grass").
extern "C" __declspec(dllexport) int __cdecl Weather_GetFeatures() {
    return 1;
}
extern "C" __declspec(dllexport) const char* __cdecl Weather_GetWeatherText() {
    static thread_local std::string copy;
    copy = weatherText();
    return copy.c_str();
}
extern "C" __declspec(dllexport) const char* __cdecl Weather_GetLastError() {
    static thread_local std::string copy;
    {
        std::lock_guard<std::mutex> lock(gWeatherApiMutex);
        copy = gWeatherLastError;
    }
    return copy.c_str();
}

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        gWeatherModule = instance;
        DisableThreadLibraryCalls(instance);
    }
    return TRUE;
}
