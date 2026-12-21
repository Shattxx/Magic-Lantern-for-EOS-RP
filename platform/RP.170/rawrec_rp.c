/** \file
 * EOS RP 1.7.0: RAW record test, stage 1 = frame-synchronous uncompressed capture (personal build, not for upstream).
 *
 * Movie > RAW rec test (RP). A menu-started, fixed-duration recorder test. Port of the core of the EOS R fork's
 * src/rectest_r.c (riz/eosr-dmlog): the "v13" frame sync (EDMAC port-3 complete-CBR hook + HPTimer survey, timer
 * fallback, duplicate / tear checks), the v11/v12 M2M EDMAC crop copy (Canon's EFsCropVcopy sequence), the v12
 * shoot_malloc chunk ring + batched card writer, the v15 MLV writer (pack unit in ML bit order, 12/10-bit through
 * Canon's pack unit as found by the fork's v14.1 test), v16.7 OB / active area in RAWI, v17 copy self-test with the
 * run's exact geometry. Left out (later stages): REC button, CRX lossless, audio, pre-record, HFR, 4K tall,
 * silent pictures, USB export, menu sidebar.
 *
 * RP addresses: rp-port/analyse/raw-port-dma.md (each checked by disassembly there; the ones used here re-checked:
 * Mem1Path init 0xE0379B84 sets +0x50 = 1 right after RegisterEDmacCompleteCBR(3, 0xE03796ED, 0); the per-frame
 * setup 0xE0379BE6 copies +0x18 -> +0x10 and programs port-3 xsize = (+0x10 * 7) >> 2 = width * 14 / 8 and the pack
 * config at +0x64, exactly as on the R).
 *
 * One run:
 *  1. waits for ML's menu to close and LiveView to come back (lv is 0 for up to ~3 s after the menu closes);
 *  2. needs movie mode (lv_movie_select == LVMS_ENABLE_MOVIE; is_movie_mode() is wrong on this port);
 *  3. takes Canon's resource lock {0x100AD, 0x100BB} (ERSC), switches the raw tap on (call("lv_save_raw", 1)) only if
 *     it is off, and refuses anything but Canon's FHD raw frame (2128x1208): 4K (3728x2052) is refused for now;
 *  4. MLV formats: sets Mem1Path's pack config to ML bit order (f3 = 0) and, for 12/10-bit, f2 = 1/0 with the
 *     width field +0x18 chosen so Canon's port-3 line = width * bpp / 8 (fork v14.1/v15, rt_pack_apply). These
 *     three words (+0x18, +0x6C, +0x70) are Canon RAM writes besides the CBR pointer; they are checked against
 *     Canon's default first, written under cli(), and restored at the end. "BIN 14-bit" writes none of them;
 *  5. hooks the port-3 complete CBR in Canon's EDMAC CBR table (0x76E84 + 3 * 8): the wrapper timestamps the
 *     frame end, hashes the crop's top/bottom probe rows, wakes the capture task, then calls Canon's CBR (bx lr);
 *  6. 1 s survey: HPTimer samples of the probe rows every 1 ms + the IRQ log -> frame period, readout, IRQ position;
 *     auto sync uses the IRQ only if it fires once per new, completed frame, else the HPTimer loop;
 *  7. allocates shoot_malloc contiguous chunks (16 MB, then smaller down to one frame slot if memory is short);
 *  8. copy self-test with the run's geometry, then captures for 5/10/20/60 s: one M2M EDMAC copy per frame into the
 *     chunk ring (task priority 0x12), a writer task (0x1c) writes each full chunk with one FIO_WriteFile;
 *  9. log ML/LOGS/RRECnn.TXT, survey samples ML/LOGS/RRECnn.SYN, per-frame list ML/LOGS/RRECnn.IDX,
 *     clip ML/RTnn.MLV (or ML/RTnn.BIN), parts .M00/.B01.. before ~2 GB.
 * Every DMA wait has a 500 ms timeout; on a timeout both M2M ports are reset, the session closed and the run stops.
 * No ROM patch, no property write, no SRM call.
 *
 * Stage 2 (rp-s2.0): Canon's CRX lossless encoder (crx_rp.c, port of the fork's crxtest_r.c recorder API; addresses in
 * rp-port/analyse/raw-port-crx.md "Stage 2"). Tested with the RP 1.7.0 camera from Test 9 onward. The Lossless/Compress
 * developer test remains available independently of RAW video.
 *  - "CRX encode test": one FHD frame M2M-copied (right after a frame-end IRQ) into a shoot_malloc buffer, encoded at
 *    14-bit and again at the Format's depth (10/12-bit through the pack unit in Canon's LSB-first order); every step,
 *    return code, time, the ring list and the algsmgr state go to ML/LOGS/CRXTnn.TXT; each depth is saved as a one-frame
 *    lossless MLV ML/CXnnA.MLV (14-bit) / ML/CXnnB.MLV holding the CRXV VIDF and the uncompressed source as a 'RAWV'
 *    block (Canon order), so the PC can decode and compare.
 *  - Compression: Lossless (Copy source): capture as stage 1 (M2M copy of each frame into the chunk ring, now in Canon's
 *    bit order), a compressor task (0x16) encodes each copied slot, HPCopies the result into 8 MB staging buffers in the
 *    fork's VIDF/CRXV layout (crx2mlv.py-compatible) and frees it; the writer (0x1c) writes full staging buffers.
 *    MLVI video class 0x1001 marks the clip as lossless, as in the fork.
 *  Canon RAM written in stage 2 besides stage 1's: algsmgr mgr+0x124 (encoder id 0 init flag) = 0 at the start, at a
 *  depth change and at the end (crx_rp.c). The encoder is handed back with ALGSMGR_FreeAllEncBuffer at the end.
 *
 * Stage 3 (rp-s3.0): the recorder. Movie > RAW video (RP): OFF / ON + Framing (1920x1080 / Open gate = the whole
 * 2128x1180 tap, active area x 40.., so MLV App crops the 40 black columns: 2088x1180 useful), Bit depth 10/12/14,
 * Compression Lossless / OFF, Buffer full (stop the clip / skip frames), Trigger (REC / M-Fn / custom GUI code / menu
 * only), Start/Stop (menu action, always works) and Key log (every GUI event for 20 s -> ML/LOGS/KEYS.TXT). One clip =
 * one run of the same code as the test (rt_task with c_video = 1), with no duration: it records until the trigger /
 * Start/Stop, card nearly full, an error (DMA / encoder timeout, no frame IRQ for 1 s = LiveView lost, writer error,
 * left movie mode), or the first dropped frame (Buffer full = Stop clip, default: the clip stays continuous; uncompressed
 * is then a ~2 s burst). Per-frame logs are rings (last 3200 frames), the timeline is one line per 10 s (2 h), VIDF
 * timestamps are 64-bit: no fixed per-run limit. Clip: ML/Mddthhmm.MLV (t = '-', then A..Z if that minute is taken),
 * parts .M00, .M01.. every ~2 GB (crx2mlv.py and MLV App pick them up); log ML/LOGS/RAWVnn.TXT (no .SYN/.IDX/.CXF).
 * The MLV header also carries WBAL / EXPO / LENS from ML's lens_info, filled once at the clip start (read-only).
 * Trigger: platform hook handle_gui_event_early() (core patch, src/gui.c: called by ml_gui_main_task for every event
 * of any type, before ML's handlers and Canon's; 0 = swallowed). While RAW video is ON and lv_movie_select is movie,
 * the trigger's press code (and press + 1, the release) never reaches Canon, so Canon can't start its H.264 recording;
 * OFF or photo mode: nothing is touched. On screen: red dot, elapsed time, buffer fill, card MB/s (bmp_printf every
 * 250 ms from the low-priority run task); NotifyBox at the end. Lossless 10-bit refuses frame rates other than
 * 23.98/24/25/29.97/30 and starts with a warning at 50/59.94. ALL-I (allirp_rp.c) doesn't change the movie size while
 * RAW video is ON or a run is active. Canon RAM written: as stage 1 + 2, nothing new.
 *
 * Stage 4 (rp-s4.0): 4K and "1 frame of N" (silent burst through the video path). Canon movie size 4K 25p gives the
 * 3728x2052 raw frame (RAWP03, test 5: black columns 0-119, black rows 0-43, active 3608x2008 = 7.2 MP). It is recorded
 * whole lines from row 44 (3728x2008, the 120 black columns flagged outside the active area), whatever Framing says.
 * 10-bit: width field 2663 -> port-3 line 4660 bytes = 3728 x 10 / 8 exactly (12-bit has no exact width: refused);
 * 14-bit: Canon's own format. One raw slot per chunk (9.4 MB at 10-bit), raw ring ~38 MB, 12 MB staging buffers (x4).
 * Keep frames (Auto / All / 1 of 2..5, Auto = all in FHD, 1 of 4 in 4K): the capture copies only every Nth frame
 * event (the others are not drops); the MLV frame rate is the sensor rate / N (25p, 1 of 4 = 6.25 fps). Exposure =
 * Canon's movie exposure (movie M: any shutter speed). Canon RAM written: as before, nothing new.
 */

#include "dryos.h"
#include "menu.h"
#include "bmp.h"
#include "fio-ml.h"
#include "propvalues.h"
#include "property.h"
#include "timer.h"
#include "mem.h"
#include "exmem.h"
#include "config.h"
#include "version.h"
#include "lens.h"
#include "raw.h"
#include "gui-common.h"
#include "../../modules/raw_video/mlv_rec/mlv.h"   /* WBAL / EXPO / LENS structs, as mlv_rec / mlv_lite */

#define RR_VER "rp-s4.0"

/* ---- crx_rp.c: Canon CRX encoder driver (stage 2) ---- */
extern uint32_t crx_rp_mgr(void);
extern uint32_t crx_rp_mgr_field(uint32_t off);
extern int crx_rp_hpc_channels(void);
extern int crx_rp_begin(void);
extern int crx_rp_depth(int bpp);
extern uint32_t *crx_rp_encode(uint32_t w, uint32_t h, uint32_t bpp, uint32_t addr, uint32_t line, int ms, uint32_t *us, int *rc);
extern int crx_rp_parts(uint32_t *hd, uint32_t *ha, uint32_t *hs, uint32_t *n, uint32_t **ea, uint32_t **es);
extern uint32_t crx_rp_free(uint32_t *hd, uint32_t b108, uint32_t b10c);
extern int crx_rp_copy(uint32_t dst, uint32_t src, uint32_t len);
extern int crx_rp_end(void);
extern void crx_rp_snapshot(uint32_t *o);
extern volatile uint32_t crx_rp_hpc_retries, crx_rp_hpc_lost, crx_rp_free_lag;
#define X_ENC_MS     2000                               /* encode wait (fork: 2 s; FHD encodes in ~4-5 ms on the R) */
#define X_TEST_MS    3000                               /* encode wait in the single-frame test */

/* ---- Canon functions, RP 1.7.0 (raw-port-dma.md; Thumb, +1 as in the R fork) ---- */
static void *(*const ErscCreateLockEntry)(uint32_t *ids, int n) = (void *)0xE058EFAB;   /* R 0xE054761F */
static int   (*const ErscLock)(void *entry)                     = (void *)0xE058F193;   /* R 0xE0547807 */
static int   (*const ErscUnlock)(void *entry)                   = (void *)0xE058F22D;   /* R 0xE05478A7 */
static int   (*const ErscDelete)(void *entry)                   = (void *)0xE058F08F;   /* R 0xE0547703 */
static int   (*const ErscCheck)(void *entry)                    = (void *)0xE058F125;   /* R 0xE0547799; 0 free, 0x1F busy */
static void  (*const PwrSubChipOn)(const void *list)            = (void *)0xE05CB56F;   /* R 0xE0671743 */
static void  (*const PwrSubChipOff)(const void *list)           = (void *)0xE05CB59D;   /* R 0xE0671771 */
static void  (*const M2mSetup)(uint32_t *ports)                 = (void *)0xE07399E1;   /* R 0xE0712BAD; {rd, wr} */
static void  (*const M2mSetCbr)(void (*cbr)(void *), void *ctx) = (void *)0xE0739AD5;   /* R 0xE0712CA1 */
static void  (*const M2mResetCbr)(void)                         = (void *)0xE0739ADF;   /* R 0xE0712CAB */
static void  (*const M2mSetAddr)(uint32_t *addr)                = (void *)0xE0739BBB;   /* R 0xE0712D87; {src, dst} */
static void  (*const M2mSetInfo)(uint32_t *p)                   = (void *)0xE0739BD5;   /* R 0xE0712DA1; {rd_info*, wr_info*, bitmode} */
static void  (*const M2mStart)(void)                            = (void *)0xE0739AEB;   /* R 0xE0712CB7 */
static void  (*const EdmacUnregCbr)(int port)                   = (void *)0xE057E81F;   /* R 0xE0535E17 */
static void  (*const EdmacBoomerOff)(int port)                  = (void *)0xE057E979;   /* R 0xE0535F77 */
static void  (*const EdmacReset)(int port)                      = (void *)0xE057E3ED;   /* R 0xE0535999 */

extern int GetMemoryInformation(int *total, int *free);
extern int GetSizeOfMaxRegion(int *max_region);
extern int GetFreeMemForMalloc(void);

#define ERSC_MGR        0xA90C                          /* R 0x10924; +0xC = recursive lock */
#define PWR_LIST_VCOPY  ((const void *)0xE0F7D0D0)      /* R 0xE0F2673C; {0, 7}, EFsCropVcopy's list */
#define RT_RD_PORT      0x2E
#define RT_WR_PORT      0x0D

#define RT_PATH         0x183BC                         /* Mem1Path (R 0x133CC); +0x50 = initialised */
#define RT_UNC          0x40000000
#define RT_PACK_REG     0xD0422224u                     /* pack unit 2 config word (log only) */
#define EDMAC_CBR_TABLE 0x76E84                         /* R 0x73DE8: {cbr, ctx} per port */
#define M1_PORT         3
#define M1_CBR_CANON    0xE03796ED                      /* R 0xE0638681: Mem1Path's complete CBR, bx lr */

/* Canon FHD raw frame (camera, RAW probe v2 2026-12-08: RAWP00-02) */
#define RR_FHD_W        2128
#define RR_FHD_H        1208
#define RR_4K_W         3728
#define RR_4K_H         2052
#define RR_OB_LEFT      40                              /* measured 39-40 black columns; 40 keeps the Bayer phase */
#define RR_OB_TOP       28                              /* measured 28 black rows */
#define RR_4K_OBL       120                             /* 4K (RAWP03): black columns 0-119 */
#define RR_4K_OBT       44                              /* 4K (RAWP03): black rows 0-43 */
#define RR_BLACK14      2047                            /* OB mean 2045.8-2047.6 in RAWP00-02 */
#define RR_WHITE14      16300                           /* R value (clip pile-up 16382): not measured on the RP yet */

#define RT_MAXCH        12
#define RT_CHUNK_TGT    (16 * 1024 * 1024)
#define RT_MEM_CAP      (160 * 1024 * 1024)             /* the fork's video ring: 10 x 16 MB */
#define RT_SPLIT        0x7F000000u                     /* new part file before ~2.1 GB */
#define RT_MAXFR        3200                            /* stage 2: 60 s at 50p */
#define RT_MAXW         512
#define RT_MAXTL        720                             /* timeline: 250 ms samples (test), 10 s (video: 2 h) */
#define RT_MAXIRQ       160
#define RT_NSMP         1000                            /* survey: 1 ms samples */
#define RT_LOGLEN       0x10000
#define RT_TIMEOUT      500                             /* ms per DMA wait */
#define RT_CAP_PRIO     0x12                            /* as the fork's v13 */
#define RT_WR_PRIO      0x1c
#define RT_TASK_PRIO    0x1e

/* per-frame flags in the .IDX (same as the fork) */
#define F_DROP   1                      /* no free slot: not recorded */
#define F_LATE   2                      /* timer mode: frame already there on the first poll after the wake */
#define F_TEAR   4                      /* top crop row changed before the copy started */
#define F_TOPCHG 8                      /* top crop row changed during the copy (informational) */
#define F_BOTCHG 16                     /* bottom crop row changed before the copy ended: torn */
#define F_DUP    32                     /* same bottom row as the last saved frame: skipped */

enum { SYNC_AUTO = 0, SYNC_IRQ, SYNC_TIMER };
enum { FMT_MLV14 = 0, FMT_MLV12, FMT_MLV10, FMT_BIN14 };
enum { CROP_FULL = 0, CROP_1080, CROP_800 };

static CONFIG_INT("rawrec.rp.crop", rt_crop_sel, CROP_1080);
static CONFIG_INT("rawrec.rp.dur",  rt_dur_sel, 1);
static CONFIG_INT("rawrec.rp.fmt",  rt_fmt_sel, FMT_BIN14);
static CONFIG_INT("rawrec.rp.sync", rt_sync_sel, SYNC_AUTO);
static CONFIG_INT("rawrec.rp.crx",  rt_crx_sel, 0);    /* stage 2: Compression OFF / Lossless (Copy source) */
static const int rt_dur_s[] = { 5, 10, 20, 60 };
static const char *rt_sync_name[] = { "auto", "IRQ", "timer" };
static const char *rt_fmt_name[] = { "MLV 14-bit", "MLV 12-bit", "MLV 10-bit", "BIN 14-bit (Canon order)" };
static const int rt_fmt_bpp[] = { 14, 12, 10, 14 };
static const uint16_t rt_crop_wh[][2] = { { 0, 0 }, { 1920, 1080 }, { 1920, 800 } };

static volatile int rt_busy;
static int rt_runs, rt_run_id;
static char rt_last[80] = "";

/* ---- stage 3: RAW video settings / state ---- */
static int rv_enable = 0;                          /* not saved: RAW video OFF at every power-on */
static CONFIG_INT("rawvid.rp.frame", rv_frame, 0);     /* 0 = 1920x1080, 1 = open gate (2128x1180, active 2088x1180) */
static int rv_bpp_sel = 0;                         /* 10 / 12 / 14-bit; not saved: 10-bit at every power-on */
static CONFIG_INT("rawvid.rp.comp",  rv_comp, 0);      /* 0 = lossless (CRX), 1 = OFF */
static CONFIG_INT("rawvid.rp.full",  rv_full_pol, 0);  /* buffer full: 0 = stop the clip, 1 = skip frames */
static CONFIG_INT("rawvid.rp.trig",  rv_trig, 3);      /* 0 = REC, 1 = M-Fn, 2 = custom code, 3 = menu only (default: the RP REC code is unknown) */
static CONFIG_INT("rawvid.rp.code",  rv_code, 0x21);   /* custom press code (release = code + 1) */
static CONFIG_INT("rawvid.rp.skip",  rv_skip, 0);      /* stage 4: 0 = Auto (FHD all, 4K 1 of 4), N = 1 frame of N,
                                                         * RV_SKIP_ADAPT = 1 of 2, 1 of 4 while the buffer is nearly full */
#define RV_SKIP_ADAPT 6
static const int rv_bpp_val[] = { 10, 12, 14 };
enum { TRIG_REC = 0, TRIG_MFN, TRIG_CUSTOM, TRIG_MENU };
enum { RV_IDLE = 0, RV_SETUP, RV_REC, RV_STOP };
static volatile int c_video;            /* the run is a RAW video clip (else the stage 1/2 test) */
static volatile int rv_state, rv_stop_req;
static int rv_clips;
static char rv_clip[16] = "";           /* "M08-1234" */
static uint32_t rv_t0_ms;

int rawrec_rp_busy(void) { return rt_busy; }                                   /* allirp_rp.c */
int rawrec_rp_holds_movie_size(void) { return rv_enable || rt_busy; }          /* allirp_rp.c: no ALL-I size change */
extern int alli_rp_movie_setting(uint32_t *out);                                /* allirp_rp.c */

/* ---- log: ML/LOGS/RRECnn.TXT, appended in pieces ---- */
static char *rt_logbuf;
static int rt_loglen;
static char rt_logname[32];

static void rt_printf(const char *fmt, ...)
{
    if (!rt_logbuf || rt_loglen > RT_LOGLEN - 200) return;
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(rt_logbuf + rt_loglen, RT_LOGLEN - rt_loglen, fmt, ap);
    va_end(ap);
    if (n > 0) rt_loglen += MIN(n, RT_LOGLEN - rt_loglen - 1);
}

static void rt_flush(void)
{
    if (!rt_logbuf || !rt_loglen || !rt_logname[0]) return;
    FILE *f = FIO_CreateFileOrAppend(rt_logname);
    if (f)
    {
        FIO_WriteFile(f, rt_logbuf, rt_loglen);
        FIO_CloseFile(f);
    }
    rt_loglen = 0;
}

static inline uint32_t rt_us(void) { return (uint32_t)get_us_clock(); }
#define RT_DMA_TIMER() GET_DIGIC_TIMER()
#define RT_DMB() asm volatile("dmb" ::: "memory")
static inline uint32_t d20(uint32_t a, uint32_t b) { return (a - b) & 0xFFFFF; }   /* DIGIC timer difference */

static void sort_u32(uint32_t *v, int n)
{
    for (int i = 1; i < n; i++)
        for (int j = i; j > 0 && v[j - 1] > v[j]; j--) { uint32_t t = v[j]; v[j] = v[j - 1]; v[j - 1] = t; }
}

static uint32_t median_u32(uint32_t *v, int n)
{
    if (n <= 0) return 0;
    sort_u32(v, n);
    return n & 1 ? v[n / 2] : (v[n / 2 - 1] + v[n / 2]) / 2;
}

/* ---- EDMAC m2m (Canon's EFsCropVcopy sequence; fork rt_lock/rt_begin/rt_end/rt_fail/rt_copy) ---- */
static uint32_t rt_res_ids[2] = { 0x000100AD, 0x000100BB };    /* RP ROM 0xE0F7D764, same as R */
static void *rt_entry;
static int rt_locked, rt_begun;
static struct semaphore *rt_dsem;
static volatile uint32_t rt_cbr_t, rt_cbr_n;
struct rt_info { uint32_t w[15]; };     /* off1s off1a off1b off2s off2a off2b off3 xs xa xb ys ya yb xn yn */
static struct rt_info rt_ri, rt_wi;

static void rt_cbr(void *ctx)
{
    rt_cbr_t = RT_DMA_TIMER();
    rt_cbr_n++;
    give_semaphore(rt_dsem);
}

static int rt_lock(void)
{
    rt_entry = ErscCreateLockEntry(rt_res_ids, 2);
    if (!rt_entry) return -1;
    void *rl = (void *)MEM(ERSC_MGR + 0x0C);
    AcquireRecursiveLock(rl, 0);
    int st = ErscCheck(rt_entry);
    ReleaseRecursiveLock(rl);
    if (st) return st;
    st = ErscLock(rt_entry);
    rt_locked = !st;
    return st;
}

static void rt_unlock(void)
{
    if (rt_locked) { ErscUnlock(rt_entry); rt_locked = 0; }
    if (rt_entry) { ErscDelete(rt_entry); rt_entry = 0; }
}

static void rt_begin(void)
{
    PwrSubChipOn(PWR_LIST_VCOPY);
    uint32_t ports[2] = { RT_RD_PORT, RT_WR_PORT };
    M2mSetup(ports);
    M2mSetCbr(rt_cbr, 0);
    rt_begun = 1;
}

static void rt_end(void)
{
    if (!rt_begun) return;
    M2mResetCbr();
    EdmacUnregCbr(RT_RD_PORT);
    EdmacUnregCbr(RT_WR_PORT);
    EdmacBoomerOff(RT_WR_PORT);
    PwrSubChipOff(PWR_LIST_VCOPY);
    rt_begun = 0;
}

static void rt_fail(void)
{
    EdmacReset(RT_RD_PORT);
    EdmacReset(RT_WR_PORT);
    rt_end();
}

static int rt_copy(uint32_t src, uint32_t src_pitch, uint32_t dst, uint32_t row_bytes, uint32_t rows, uint32_t *dma_us)
{
    memset(&rt_ri, 0, sizeof(rt_ri));
    memset(&rt_wi, 0, sizeof(rt_wi));
    rt_ri.w[2] = src_pitch - row_bytes; rt_ri.w[9] = row_bytes; rt_ri.w[12] = rows - 1;
    rt_wi.w[9] = row_bytes; rt_wi.w[12] = rows - 1;
    uint32_t a[2] = { src, dst };
    uint32_t p[3] = { (uint32_t)&rt_ri, (uint32_t)&rt_wi, 0 };
    M2mSetAddr(a);
    M2mSetInfo(p);
    uint32_t n0 = rt_cbr_n;
    uint32_t t0 = RT_DMA_TIMER();
    M2mStart();
    int r = take_semaphore(rt_dsem, RT_TIMEOUT);
    if (r || rt_cbr_n == n0) { *dma_us = 0; return r ? r : -1; }
    *dma_us = d20(rt_cbr_t, t0);
    return 0;
}

/* ---- frame geometry ---- */
static uint32_t m1_w, m1_h, pitch, ubuf, r_top, r_bot, m1_frame14;
static int c_bpp = 14, c_mlv;
static int c_crx;                       /* stage 2: lossless (CRX) clip */
static uint32_t c_rb, c_ch, c_cw, c_x0, c_y0, c_src, frame_bytes, slot_bytes, slot_pre, slot_null;
static int c_flat;                      /* RP: the crop is whole MEM1 rows, copied as one contiguous block */
static uint32_t c_obl = RR_OB_LEFT, c_obt = RR_OB_TOP;   /* stage 4: black borders of this run's raw frame */
static int c_4k;                        /* stage 4: Canon's 4K raw frame (3728x2052) */
static volatile int c_skip = 1;         /* stage 4: record 1 frame event of c_skip (changed by rt_adapt) */
static int c_skip0 = 1, c_skip_slow;    /* stage 4.1: starting N; adaptive: N while the buffer is nearly full (0 = off) */
#define RT_ADMAX 64
static uint32_t ad_ms[RT_ADMAX];        /* stage 4.1: switch times (ms from the first frame), skip in the low bits */
static int ad_n;
static uint32_t c_evn;                  /* stage 4: frame events seen by the capture loop */

/* RP: every line of the 2128-px frame is only 4/8-byte aligned (3724/3192/2660 bytes at 14/12/10-bit; the R's
 * 2304-px lines were 16-byte aligned). When the crop is whole lines, the frame is one contiguous block: copy it as
 * equal 16-byte-multiple "rows" of up to 8 KB that divide its size. 0 = found. */
static int rt_flat_geom(uint32_t total, uint32_t *rb, uint32_t *rows)
{
    if (total % 16) return -1;
    for (uint32_t b = 8192; b >= 1024; b -= 16)
        if (total % b == 0) { *rb = b; *rows = total / b; return 0; }
    return -1;
}

/* copy `rows` crop rows starting at src (in MEM1) to dst */
static int rt_copy_rows(uint32_t src, uint32_t dst, uint32_t rows, uint32_t *us)
{
    uint32_t rb, n;
    if (c_flat && !rt_flat_geom(rows * c_rb, &rb, &n)) return rt_copy(src, rb, dst, rb, n, us);
    return rt_copy(src, pitch, dst, c_rb, rows, us);
}

/* ---- buffers: shoot_malloc contiguous chunks (fork v12), RP: shrinking when memory is short ---- */
struct rt_chunk { struct memSuite *suite; uint32_t base, size; int cap; volatile int state; volatile int n; };
enum { CH_FREE = 0, CH_FILL, CH_FULL };
static struct rt_chunk ch[RT_MAXCH];
static int nch;
static uint32_t mem_total, mem_alloc_ms, mem_fails;
static uint32_t x_mem;                   /* stage 2: lossless staging bytes */

static int rt_total_slots(void)
{
    int s = 0;
    for (int i = 0; i < nch; i++) s += ch[i].cap;
    return s;
}

static void rt_free_chunks(void)
{
    for (int i = 0; i < nch; i++) if (ch[i].suite) shoot_free_suite(ch[i].suite);
    memset(ch, 0, sizeof(ch));
    nch = 0;
}

/* chunks of up to 16 MB (whole slots); when one can't be had, try half as many slots, down to one slot.
 * Stops at RT_MAXCH chunks or cap bytes (RT_MEM_CAP; stage 2 lossless: RT_XRAW_CAP). Never calls SRM. */
static void rt_alloc_chunks(uint32_t cap, uint32_t kmax)
{
    uint32_t t0 = get_ms_clock();
    uint32_t k = MAX(1, MIN(kmax, RT_CHUNK_TGT / slot_bytes));
    mem_total = 0; mem_fails = 0;
    while (nch < RT_MAXCH && mem_total + k * slot_bytes <= cap)
    {
        uint32_t want = k * slot_bytes + 4096;
        struct memSuite *s = shoot_malloc_suite_contig(want);
        struct memChunk *c = s ? GetFirstChunkFromSuite(s) : 0;
        uint32_t a = c ? (uint32_t)GetMemoryAddressOfMemoryChunk(c) : 0;
        uint32_t sz = c ? (uint32_t)GetSizeOfMemoryChunk(c) : 0;
        if (s && (!c || sz < want))
        {
            rt_printf("chunk %d: %d bytes, less than the %d requested: dropped\n", nch, sz, want);
            shoot_free_suite(s);
            s = 0;
        }
        if (!s)
        {
            mem_fails++;
            rt_printf("shoot_malloc_suite_contig(%d) = %d slots: no memory\n", want, k);
            if (k == 1) break;
            k = k / 2;
            continue;
        }
        memset(&ch[nch], 0, sizeof(ch[nch]));
        ch[nch].suite = s;
        ch[nch].base = ((uint32_t)UNCACHEABLE(a) + 4095) & ~4095;
        ch[nch].size = k * slot_bytes;
        ch[nch].cap = k;
        ch[nch].state = CH_FREE;
        rt_printf("chunk %d at %08x (used from %08x), %d bytes, %d frame slots\n", nch, a, ch[nch].base, sz, k);
        mem_total += k * slot_bytes;
        nch++;
    }
    sync_caches();                      /* no dirty cache lines may later land on DMA-written data */
    mem_alloc_ms = get_ms_clock() - t0;
}

/* slot size changed (copy fallback): recount the slots of every chunk, drop chunks that hold none */
static void rt_reslot(void)
{
    int j = 0;
    for (int i = 0; i < nch; i++)
    {
        ch[i].cap = ch[i].size / slot_bytes;
        if (ch[i].cap > 0) { if (j != i) ch[j] = ch[i]; j++; }
        else shoot_free_suite(ch[i].suite);
    }
    for (int i = j; i < nch; i++) memset(&ch[i], 0, sizeof(ch[i]));
    nch = j;
}

/* ---- MEM1 row probes ---- */
static uint32_t rt_probe(uint32_t row)
{
    uint32_t h = 0x811C9DC5;
    for (int s = 1; s <= 3; s++)
    {
        const volatile uint32_t *p = (const volatile uint32_t *)(ubuf + row * pitch + ((pitch * s / 4) & ~3));
        for (int i = 0; i < 4; i++) h = (h ^ p[i]) * 0x01000193;
    }
    return h;
}

/* value once the row has been unchanged for 50 us */
static uint32_t rt_probe_stable(uint32_t row)
{
    uint32_t a = rt_probe(row);
    uint32_t t0 = rt_us(), t = t0;
    for (;;)
    {
        uint32_t b = rt_probe(row);
        uint32_t now = rt_us();
        if (b != a) { a = b; t = now; continue; }
        if (now - t >= 50 || now - t0 > 2000) break;
    }
    return a;
}

/* ---- frame-end IRQ hook (fork v13) ---- */
static struct semaphore *rt_fsem;       /* wakes the capture task (IRQ, HPTimer) */
static uint32_t hook_orig;
static int hook_on;
static volatile uint32_t irq_seq, irq_n, irq_t, irq_top, irq_bot;
static volatile int irq_armed, irq_log_on, irq_log_n;
struct rt_ev { uint32_t t, top, bot; };
static struct rt_ev *irq_log;           /* allocated once, never freed (the ISR may use it) */

static void rt_m1_isr(void *ctx)
{
    uint32_t t = RT_DMA_TIMER();
    uint32_t top = rt_probe(r_top), bot = rt_probe(r_bot);
    irq_seq++;
    RT_DMB();
    irq_t = t; irq_top = top; irq_bot = bot; irq_n++;
    RT_DMB();
    irq_seq++;
    if (irq_log_on && irq_log_n < RT_MAXIRQ)
    {
        irq_log[irq_log_n].t = t; irq_log[irq_log_n].top = top; irq_log[irq_log_n].bot = bot;
        irq_log_n++;
    }
    if (irq_armed) give_semaphore(rt_fsem);
    ((void (*)(void *))hook_orig)(ctx);
}

static int rt_hook(void)
{
    uint32_t e = EDMAC_CBR_TABLE + M1_PORT * 8;
    uint32_t cbr = MEM(e), ctx = MEM(e + 4), init = MEM(RT_PATH + 0x50);
    rt_printf("port 3 complete CBR %08x ctx %08x, Mem1Path initialised %d\n", cbr, ctx, init);
    if (cbr != M1_CBR_CANON || init != 1) { rt_printf("not Canon's Mem1Path CBR: no IRQ hook\n"); return -1; }
    hook_orig = cbr;
    irq_n = 0;
    RT_DMB();
    MEM(e) = (uint32_t)&rt_m1_isr;
    hook_on = 1;
    return 0;
}

static void rt_unhook(void)
{
    if (!hook_on) return;
    uint32_t e = EDMAC_CBR_TABLE + M1_PORT * 8;
    irq_armed = 0; irq_log_on = 0;
    if (MEM(e) == (uint32_t)&rt_m1_isr) { MEM(e) = hook_orig; rt_printf("IRQ hook removed, %d IRQs seen\n", irq_n); }
    else rt_printf("IRQ hook was already replaced by Canon (%08x), left alone\n", MEM(e));
    hook_on = 0;
}

static int rt_irq_snapshot(uint32_t *n, uint32_t *t, uint32_t *top, uint32_t *bot)
{
    for (int i = 0; i < 100; i++)
    {
        uint32_t s1 = irq_seq;
        RT_DMB();
        *n = irq_n; *t = irq_t; *top = irq_top; *bot = irq_bot;
        RT_DMB();
        if (s1 == irq_seq && !(s1 & 1)) return 0;
    }
    return -1;
}

/* ---- HPTimer: self-check, survey sampler, wake-up ---- */
static volatile uint32_t hpt_fired;
static int hpt_ok;
static struct rt_ev *smp;
static volatile int smp_n, smp_over;

static void rt_hpt_chk(int last_expiry, void *p) { hpt_fired = RT_DMA_TIMER(); give_semaphore(rt_fsem); }
static void rt_hpt_wake(int last_expiry, void *p) { give_semaphore(rt_fsem); }

static void rt_smp_over(int last_expiry, void *p);
static void rt_smp_cbr(int last_expiry, void *p)
{
    if (smp_n < RT_NSMP)
    {
        smp[smp_n].t = RT_DMA_TIMER(); smp[smp_n].top = rt_probe(r_top); smp[smp_n].bot = rt_probe(r_bot);
        smp_n++;
    }
    if (smp_n < RT_NSMP) SetHPTimerNextTick(last_expiry, 1000, rt_smp_cbr, rt_smp_over, 0);
    else give_semaphore(rt_fsem);
}

static void rt_smp_over(int last_expiry, void *p)
{
    smp_over++;
    if (smp_n < RT_NSMP && smp_over < 200) SetHPTimerAfterNow(1000, rt_smp_cbr, rt_smp_over, 0);
    else give_semaphore(rt_fsem);
}

static void rt_drain(struct semaphore *s)
{
    for (int i = 0; i < 1000 && !take_semaphore(s, 1); i++) ;
}

/* ---- survey: 1 s of 1 ms samples + IRQ log (fork rt_survey, HFR parts left out) ---- */
static uint32_t sv_est, sv_irq_med, sv_readout, sv_irq_after_bot, sv_irq_to_top;
static int sv_irq_n, sv_irq_new, sv_bot_events, sv_irq_chk, sv_irq_settled;

static void rt_survey(void)
{
    sv_est = sv_irq_med = sv_readout = sv_irq_after_bot = sv_irq_to_top = 0;
    sv_irq_n = sv_irq_new = sv_bot_events = sv_irq_chk = sv_irq_settled = 0;
    smp_n = 0; smp_over = 0; irq_log_n = 0;
    irq_log_on = hook_on;
    rt_drain(rt_fsem);
    uint32_t t0 = get_ms_clock();
    if (hpt_ok)
    {
        int r = SetHPTimerAfterNow(1000, rt_smp_cbr, rt_smp_over, 0);
        if (r & 1) { rt_printf("survey: SetHPTimerAfterNow returned %d\n", r); msleep(1000); }
        else take_semaphore(rt_fsem, 3000);
    }
    else msleep(1000);
    irq_log_on = 0;
    int ns = smp_n, ni = irq_log_n;
    smp_n = RT_NSMP;                    /* a late HPTimer tick (3 s timeout) stops writing samples */
    rt_printf("survey: %d samples (%d overruns), %d IRQs, %d ms\n", ns, smp_over, ni, get_ms_clock() - t0);

    uint32_t *bt = malloc(3 * 200 * sizeof(uint32_t));
    if (!bt) { rt_printf("survey: no memory for analysis\n"); return; }
    uint32_t *tt = bt + 200, *tmp = bt + 400;
    int nb = 0, nt = 0, k;
    for (int i = 1; i < ns; i++)
    {
        if (smp[i].bot != smp[i - 1].bot && nb < 200 && (!nb || d20(smp[i].t, bt[nb - 1]) > 3000)) bt[nb++] = smp[i].t;
        if (smp[i].top != smp[i - 1].top && nt < 200 && (!nt || d20(smp[i].t, tt[nt - 1]) > 3000)) tt[nt++] = smp[i].t;
    }
    sv_bot_events = nb;
    k = 0;
    for (int i = 1; i < nb; i++) tmp[k++] = d20(bt[i], bt[i - 1]);
    sv_est = median_u32(tmp, k);
    k = 0;                              /* readout: top change -> following bottom change */
    for (int i = 0; i < nb; i++)
    {
        uint32_t best = 0xFFFFFFFF;
        for (int j = 0; j < nt; j++) { uint32_t d = d20(bt[i], tt[j]); if (d < best) best = d; }
        if (best < (sv_est ? sv_est : 200000)) tmp[k++] = best;
    }
    sv_readout = median_u32(tmp, k);

    sv_irq_n = ni;
    k = 0;
    for (int i = 1; i < ni; i++) { tmp[k++] = d20(irq_log[i].t, irq_log[i - 1].t); if (irq_log[i].bot != irq_log[i - 1].bot) sv_irq_new++; }
    sv_irq_med = median_u32(tmp, k);
    k = 0;                              /* IRQ: time since the last bottom change */
    for (int i = 0; i < ni; i++)
    {
        uint32_t best = 0xFFFFFFFF;
        for (int j = 0; j < nb; j++) { uint32_t d = d20(irq_log[i].t, bt[j]); if (d < best) best = d; }
        if (best < 500000) tmp[k++] = best;
    }
    sv_irq_after_bot = median_u32(tmp, k);
    k = 0;                              /* IRQ: time until the next top change */
    for (int i = 0; i < ni; i++)
    {
        uint32_t best = 0xFFFFFFFF;
        for (int j = 0; j < nt; j++) { uint32_t d = d20(tt[j], irq_log[i].t); if (d < best) best = d; }
        if (best < 500000) tmp[k++] = best;
    }
    sv_irq_to_top = median_u32(tmp, k);
    /* the IRQ must mark a frame that has just completed: the bottom probe row changed within the last 8 ms (+ the
     * time of the rows below a probe row higher than the fork's standard one), and the next frame hasn't reached the
     * top probe row yet (no top change within 1 ms after the IRQ). Thresholds as the fork's v17.1 (24-30p). */
    uint32_t pm = MAX(107, m1_h * 107 / 1290), lim = 8000;
    if (sv_readout && r_bot > r_top + 64 && m1_h > pm && r_bot < m1_h - pm)
        lim += (uint32_t)((uint64_t)(m1_h - pm - r_bot) * sv_readout / (r_bot - r_top));
    lim = MIN(lim, 20000);
    uint32_t ntmin = 1000;
    if (nb)
        for (int i = 0; i < ni; i++)
        {
            uint32_t ab = 0xFFFFFFFF, nt_ = 0xFFFFFFFF;
            for (int j = 0; j < nb; j++) { uint32_t d = d20(irq_log[i].t, bt[j]); if (d < ab) ab = d; }
            for (int j = 0; j < nt; j++) { uint32_t d = d20(tt[j], irq_log[i].t); if (d < nt_) nt_ = d; }
            if (ab > 500000) continue;      /* no sample coverage around this IRQ */
            sv_irq_chk++;
            if (ab < lim && nt_ > ntmin) sv_irq_settled++;
        }
    rt_printf("survey: %d bottom-row changes, %d top-row changes, period %d us; readout (top->bottom probe row) %d us\n",
              nb, nt, sv_est, sv_readout);
    rt_printf("survey: IRQ period %d us, %d of %d IRQ intervals had a new bottom row; IRQ %d us after the bottom-row "
              "change; next top-row change %d us after the IRQ\n", sv_irq_med, sv_irq_new, ni > 1 ? ni - 1 : 0,
              sv_irq_after_bot, sv_irq_to_top);
    rt_printf("survey: IRQ right after a completed frame (bottom row changed < %d.%d ms before, top row not within %d us) "
              "in %d of %d checked IRQs\n", lim / 1000, lim / 100 % 10, ntmin, sv_irq_settled, sv_irq_chk);

    char n[40]; snprintf(n, sizeof(n), "ML/LOGS/RREC%02d.SYN", rt_run_id);
    FILE *f = c_video ? 0 : FIO_CreateFile(n);      /* stage 3: no survey file per clip */
    if (f)
    {
        uint32_t hdr[4] = { 0x4E595352, ns, ni, sizeof(struct rt_ev) };   /* "RSYN", samples, IRQs, record size */
        FIO_WriteFile(f, hdr, sizeof(hdr));
        if (ns) FIO_WriteFile(f, smp, ns * sizeof(struct rt_ev));
        if (ni) FIO_WriteFile(f, irq_log, ni * sizeof(struct rt_ev));
        FIO_CloseFile(f);
    }
    free(bt);
}

/* ---- copy self-test with the run's geometry (fork v17): pattern in chunk 0 laid out like MEM1, copied to chunk 1
 * the way frames will be, every word compared. 0 = exact, -1 = mismatch, -2 = DMA timeout ---- */
static int rt_copy_selftest(void)
{
    uint32_t xoff = c_x0 * c_bpp / 8;
    uint32_t sb = ch[0].base, db = ch[1].base;
    uint32_t rows = MIN(64, MIN((ch[0].size - xoff) / pitch, ch[1].size / c_rb));
    rows &= ~1;
    if (rows < 2) { rt_printf("!! copy self-test: chunks too small\n"); return -1; }
    for (uint32_t r = 0; r < rows; r++)
        for (uint32_t i = 0; i < pitch / 4; i++) MEM(sb + r * pitch + 4 * i) = 0xA5000000u ^ (r << 16) ^ i;
    for (uint32_t i = 0; i < rows * c_rb / 4; i++) MEM(db + 4 * i) = 0xEEEEEEEEu;
    uint32_t us = 0;
    if (rt_copy_rows(sb + xoff, db, rows, &us)) { rt_printf("!! copy self-test: DMA timed out\n"); return -2; }
    int bad = 0;
    for (uint32_t r = 0; r < rows; r++)
        for (uint32_t j = 0; j < c_rb / 4; j++)
        {
            uint32_t got = MEM(db + r * c_rb + 4 * j), want = MEM(sb + r * pitch + xoff + 4 * j);
            if (got != want)
            {
                if (!bad) rt_printf("!! copy self-test: row %d byte %d: got %08x, want %08x\n", r, 4 * j, got, want);
                bad++;
                break;                      /* count rows */
            }
        }
    uint32_t frb = 0, frn = 0;
    if (c_flat) rt_flat_geom(rows * c_rb, &frb, &frn);
    rt_printf("copy self-test: %d rows, pitch %d, offset %d, %d bytes/row, row starts mod 16 = %d/%d, %s: %s (%d bad rows), dma %d us\n",
              rows, pitch, xoff, c_rb, xoff % 16, (xoff + pitch) % 16, c_flat ? "flat copy" : "strided copy",
              bad ? "MISMATCH" : "exact", bad, us);
    if (c_flat) rt_printf("  flat copy as %d x %d bytes\n", frn, frb);
    return bad ? -1 : 0;
}

/* ---- pack unit (fork v14.1 / v15 rt_pack_apply / rt_pack_restore). Canon re-applies the struct every frame
 * (RP 0xE0379C5C..0xE0379C82: +0x10 = +0x18, port-3 xsize = (+0x10 * 14) >> 3, pack cfg from +0x64). ---- */
static int pk_applied;
static uint32_t pk_orig[5], pk_w0, pk_wset;

static int rt_pack_apply(int bpp, int ml_order)
{
    for (int i = 0; i < 5; i++) pk_orig[i] = MEM(RT_PATH + 0x64 + 4 * i);
    pk_w0 = MEM(RT_PATH + 0x18);
    uint32_t md = MEM(RT_PATH);
    if (pk_orig[0] != 0 || pk_orig[1] != 1 || pk_orig[2] != 2 || pk_orig[3] != 1 || pk_orig[4] != 0)
    { rt_printf("pack cfg {%d,%d,%d,%d,%d} is not Canon's default: not touching it\n", pk_orig[0], pk_orig[1], pk_orig[2], pk_orig[3], pk_orig[4]); return -1; }
    if (md >= 0x14 || (MEM(RT_PATH + 0x28) && (md == 0xb || md == 0xf || md == 9)) || pk_w0 != MEM(RT_PATH + 0x10))
    { rt_printf("Mem1Path mode %d / width source %d vs %d: not the layout the fork tested\n", md, pk_w0, MEM(RT_PATH + 0x10)); return -1; }
    uint32_t wset = pk_w0, f2 = bpp == 14 ? 2 : bpp == 12 ? 1 : 0;   /* f2 2/1/0 = 14/12/10-bit */
    if (bpp != 14)
    {
        uint32_t lb = pk_w0 * bpp / 8;
        wset = (lb * 8 + 13) / 14;                  /* Canon sets port-3 xsize = (width * 14) >> 3 */
        if (((wset * 14) >> 3) != lb || (pk_w0 * bpp) % 8) { rt_printf("no width field gives %d bytes per line\n", lb); return -1; }
    }
    uint32_t old = cli();
    MEM(RT_PATH + 0x18) = wset;
    MEM(RT_PATH + 0x64 + 8) = f2;
    MEM(RT_PATH + 0x64 + 12) = ml_order ? 0 : 1;
    sei(old);
    pk_applied = 1;
    pk_wset = wset;
    msleep(300);
    rt_printf("pack cfg: f2=%d f3=%d, width field %d -> %d (port-3 line %d bytes); +0x10 now %d; unit reg %08x\n", f2,
              ml_order ? 0 : 1, pk_w0, wset, (wset * 14) >> 3, MEM(RT_PATH + 0x10), MEM(RT_PACK_REG));
    return 0;
}

static void rt_pack_restore(void)
{
    if (!pk_applied) return;
    uint32_t old = cli();
    MEM(RT_PATH + 0x18) = pk_w0;
    MEM(RT_PATH + 0x64 + 8) = pk_orig[2];
    MEM(RT_PATH + 0x64 + 12) = pk_orig[3];
    sei(old);
    pk_applied = 0;
    msleep(100);
    rt_printf("pack cfg restored: width field %d, +0x10 %d, f2 %d f3 %d, unit reg %08x\n", MEM(RT_PATH + 0x18),
              MEM(RT_PATH + 0x10), MEM(RT_PATH + 0x6C), MEM(RT_PATH + 0x70), MEM(RT_PACK_REG));
}

/* ---- MLV v2 writer (fork v15/v16.7, RP values) ----
 * Each slot is one MLV block group: VIDF header (32) + frameSpace (224) + frame, then a NULL block for the slack, so
 * the card writes stay whole chunks. Each file starts with MLVI+RAWI+IDNT+RTCI padded with NULL to 4 KiB (keeps the
 * chunk writes 4 KiB-aligned in the file); the MLVI frame count is rewritten when the file is closed. */
#define RT_VIDF_PRE  256
#define RT_HDR_INFO  (52 + 180 + 84 + 44)
#define RT_HDR_BYTES 4096
struct __attribute__((packed)) rt_mlvi
{
    char magic[4]; uint32_t size; char ver[8]; uint64_t guid; uint16_t file_num, file_count; uint32_t flags;
    uint16_t vclass, aclass; uint32_t vframes, aframes, fps_nom, fps_den;
};
struct __attribute__((packed)) rt_vidf
{
    char type[4]; uint32_t size; uint64_t ts; uint32_t frame; uint16_t crop_x, crop_y, pan_x, pan_y; uint32_t space;
};
struct __attribute__((packed)) rt_blk { char type[4]; uint32_t size; uint64_t ts; };
static uint32_t mlv_fps_nom, mlv_fps_den;
static uint64_t mlv_guid;
static uint8_t *mlv_hdr;
static uint32_t c_ax1, c_ay1, c_ax2, c_ay2;     /* active area in the recorded frame */

/* stage 3: as-shot metadata (ML's mlv.h structs, filled as mlv_rec's mlv_fill_wbal / _expo / _lens), once per clip */
static mlv_wbal_hdr_t rv_wbal;
static mlv_expo_hdr_t rv_expo;
static mlv_lens_hdr_t rv_lens;

static void rv_meta_fill(void)
{
    memset(&rv_wbal, 0, sizeof(rv_wbal)); memset(&rv_expo, 0, sizeof(rv_expo)); memset(&rv_lens, 0, sizeof(rv_lens));
    memcpy(rv_wbal.blockType, "WBAL", 4); rv_wbal.blockSize = sizeof(rv_wbal);
    rv_wbal.wb_mode = lens_info.wb_mode; rv_wbal.kelvin = lens_info.kelvin;
    rv_wbal.wbgain_r = lens_info.WBGain_R; rv_wbal.wbgain_g = lens_info.WBGain_G; rv_wbal.wbgain_b = lens_info.WBGain_B;
    rv_wbal.wbs_gm = lens_info.wbs_gm; rv_wbal.wbs_ba = lens_info.wbs_ba;
    memcpy(rv_expo.blockType, "EXPO", 4); rv_expo.blockSize = sizeof(rv_expo);
    if (lens_info.iso == 0) { rv_expo.isoMode = 1; rv_expo.isoValue = lens_info.iso_auto; }   /* as mlv_rec: 0 = auto */
    else { rv_expo.isoMode = 0; rv_expo.isoValue = lens_info.iso; }
    rv_expo.isoAnalog = lens_info.iso_analog_raw; rv_expo.digitalGain = lens_info.iso_digital_ev;
    rv_expo.shutterValue = lens_info.raw_shutter ? (uint64_t)(raw2shutterf(lens_info.raw_shutter) * 1000000.0f + 0.5f) : 0;
    memcpy(rv_lens.blockType, "LENS", 4); rv_lens.blockSize = sizeof(rv_lens);
    rv_lens.focalLength = lens_info.focal_len; rv_lens.focalDist = lens_info.focus_dist;
    rv_lens.aperture = lens_info.aperture * 10; rv_lens.stabilizerMode = lens_info.IS;
    rv_lens.lensID = lens_info.lens_id; rv_lens.autofocusMode = af_mode; rv_lens.flags = 0;
    char buf[33];
    snprintf(buf, sizeof(buf), "%X%08X", (uint32_t)(lens_info.lens_serial >> 32), (uint32_t)(lens_info.lens_serial & 0xFFFFFFFF));
    snprintf((char *)rv_lens.lensName, sizeof(rv_lens.lensName), "%s", lens_info.name);
    snprintf((char *)rv_lens.lensSerial, sizeof(rv_lens.lensSerial), "%s", buf);
}

static void rt_fps_of(uint32_t period_us, uint32_t *nom, uint32_t *den)
{
    static const uint32_t c[][2] = { { 24000, 1001 }, { 24000, 1000 }, { 25000, 1000 }, { 30000, 1001 }, { 30000, 1000 },
                                     { 50000, 1000 }, { 60000, 1001 } };
    *nom = period_us ? (uint32_t)(1000000000ULL / period_us) : 25000; *den = 1000;
    for (int i = 0; i < COUNT(c); i++)
    {
        uint32_t p = (uint32_t)(1000000ULL * c[i][1] / c[i][0]);
        if (period_us > p - p / 50 && period_us < p + p / 50) { *nom = c[i][0]; *den = c[i][1]; return; }
    }
}

/* active area: MEM1 black borders (RR_OB_LEFT columns, RR_OB_TOP rows) outside it; even start keeps RGGB */
static void rt_active_area(void)
{
    c_ax1 = c_x0 < c_obl ? c_obl - c_x0 : 0;
    c_ay1 = c_y0 < c_obt ? c_obt - c_y0 : 0;
    c_ax2 = c_cw; c_ay2 = c_ch;
}

static void rt_mlv_build_hdr(int file_num, uint32_t vframes)
{
    memset(mlv_hdr, 0, RT_HDR_BYTES);
    struct rt_mlvi *m = (struct rt_mlvi *)mlv_hdr;
    memcpy(m->magic, "MLVI", 4); m->size = 52; memcpy(m->ver, "v2.0", 5); m->guid = mlv_guid;
    m->file_num = file_num; m->file_count = 0; m->vframes = vframes;
    m->vclass = c_crx ? (1 | 0x1000) : 1;                         /* stage 2: 0x1000 = CRX (the fork's marker, crx2mlv.py) */
    m->fps_nom = mlv_fps_nom; m->fps_den = mlv_fps_den;
    uint8_t *p = mlv_hdr + 52;
    struct rt_blk *b = (struct rt_blk *)p;                       /* RAWI */
    memcpy(b->type, "RAWI", 4); b->size = 180;
    uint16_t *res = (uint16_t *)(p + 16); res[0] = c_cw; res[1] = c_ch;
    int32_t *ri = (int32_t *)(p + 20);                           /* raw_info, 40 words */
    /* Adobe DNG ColorMatrix2 (D65) for the EOS RP, as in LibRaw's table (check against Adobe DNG Converter) */
    static const int32_t cm[9] = { 8608, -2097, -1178, -5425, 13265, 2383, -1149, 2238, 5680 };
    ri[0] = 1; ri[2] = c_ch; ri[3] = c_cw; ri[4] = c_rb; ri[5] = frame_bytes; ri[6] = c_bpp;
    int lsh = 14 - c_bpp;                                        /* the pack unit drops low bits: 12-bit ~ /4, 10-bit ~ /16 */
    ri[7] = (RR_BLACK14 + (lsh ? 1 << (lsh - 1) : 0)) >> lsh; ri[8] = RR_WHITE14 >> lsh;
    ri[9] = 0; ri[10] = 0; ri[11] = c_ax2 - c_ax1; ri[12] = c_ay2 - c_ay1;   /* jpeg crop, relative to the active area */
    ri[13] = c_ay1; ri[14] = c_ax1; ri[15] = c_ay2; ri[16] = c_ax2;          /* active area: y1, x1, y2, x2 */
    ri[19] = 0x02010100; ri[20] = 21;                            /* RGGB (RAWP00-02: greens at (0,1)/(1,0)), D65 */
    for (int i = 0; i < 9; i++) { ri[21 + 2 * i] = cm[i]; ri[22 + 2 * i] = 10000; }
    ri[39] = 1100;
    p += 180;
    b = (struct rt_blk *)p;                                      /* IDNT */
    memcpy(b->type, "IDNT", 4); b->size = 84;
    memcpy(p + 16, "Canon EOS RP", 12);
    *(uint32_t *)(p + 48) = 0x80000433;                          /* RP model ID (FIRMWARE_ID 0x433) */
    p += 84;
    b = (struct rt_blk *)p;                                      /* RTCI */
    memcpy(b->type, "RTCI", 4); b->size = 44;
    struct tm now;
    memset(&now, 0, sizeof(now));
    LoadCalendarFromRTC(&now);
    uint16_t *t = (uint16_t *)(p + 16);
    t[0] = now.tm_sec; t[1] = now.tm_min; t[2] = now.tm_hour; t[3] = now.tm_mday; t[4] = now.tm_mon;
    t[5] = now.tm_year; t[6] = now.tm_wday; t[7] = now.tm_yday; t[8] = now.tm_isdst;
    p += 44;
    if (c_video)                                                 /* stage 3: WBAL, EXPO, LENS (filled at the clip start) */
    {
        memcpy(p, &rv_wbal, sizeof(rv_wbal)); p += sizeof(rv_wbal);
        memcpy(p, &rv_expo, sizeof(rv_expo)); p += sizeof(rv_expo);
        memcpy(p, &rv_lens, sizeof(rv_lens)); p += sizeof(rv_lens);
    }
    b = (struct rt_blk *)p;                                      /* NULL padding to RT_HDR_BYTES */
    memcpy(b->type, "NULL", 4); b->size = RT_HDR_BYTES - (uint32_t)(p - mlv_hdr);
}

static void rt_mlv_close(FILE *f, int file_num, uint32_t vframes)
{
    rt_mlv_build_hdr(file_num, vframes);
    FIO_SeekSkipFile(f, 0, SEEK_SET);
    FIO_WriteFile(f, mlv_hdr, 52);
    FIO_CloseFile(f);
}

static void rt_mlv_slot(uint32_t slot, uint32_t frame_no, uint64_t ts_us)
{
    struct rt_vidf v;
    memset(&v, 0, sizeof(v));
    memcpy(v.type, "VIDF", 4); v.size = RT_VIDF_PRE + frame_bytes; v.ts = ts_us; v.frame = frame_no;
    v.crop_x = c_x0 & ~7; v.crop_y = c_y0; v.pan_x = c_x0; v.pan_y = c_y0; v.space = RT_VIDF_PRE - sizeof(v);
    memcpy((void *)slot, &v, sizeof(v));
    if (slot_null)
    {
        struct rt_blk n = { { 'N', 'U', 'L', 'L' }, slot_null, ts_us };
        memcpy((void *)(slot + RT_VIDF_PRE + frame_bytes), &n, sizeof(n));
    }
}

/* ---- writer task (fork rt_writer, audio / pre-record parts left out) ---- */
static struct semaphore *rt_wsem;
static volatile int w_stop, w_done, w_err;
static volatile uint64_t w_bytes;
static int w_part, w_n;
static uint64_t w_us_sum;
static uint32_t w_us_min, w_us_max, w_part_frames, w_fsize;
static FILE *w_file;
static char w_name[32];
struct rt_wrec { uint32_t t_ms, us, bytes; };
static struct rt_wrec *wl;
static uint32_t rt_t0;
static uint64_t c_free0;

static void rt_part_name(char *out, int run, int part)
{
    if (c_video) { if (part) snprintf(out, 32, "ML/%s.M%02d", rv_clip, part - 1); else snprintf(out, 32, "ML/%s.MLV", rv_clip); return; }
    if (c_mlv) { if (part) snprintf(out, 32, "ML/RT%02d.M%02d", run, part - 1); else snprintf(out, 32, "ML/RT%02d.MLV", run); }
    else if (part) snprintf(out, 32, "ML/RT%02d.B%02d", run, part);
    else snprintf(out, 32, "ML/RT%02d.BIN", run);
}

/* stop before the card is full: free space at the start minus what's written, the buffer and 64 MB spare */
static int rt_card_low(void)
{
    uint64_t reserve = (uint64_t)mem_total + x_mem + (64 << 20) + (uint64_t)(w_part + 2) * RT_HDR_BYTES;
    return c_free0 && w_bytes + reserve > c_free0;
}

/* new part file when the next write of `bytes` would pass RT_SPLIT. 0 = ok, else the w_err code */
static int rt_w_split(uint32_t bytes)
{
    if (w_fsize + bytes <= RT_SPLIT) return 0;
    if (c_mlv) rt_mlv_close(w_file, w_part, w_part_frames);
    else FIO_CloseFile(w_file);
    rt_part_name(w_name, rt_run_id, ++w_part);
    w_file = FIO_CreateFile(w_name);
    w_fsize = 0; w_part_frames = 0;
    if (!w_file) return -2;
    if (c_mlv)
    {
        rt_mlv_build_hdr(w_part, 0);
        if (FIO_WriteFile(w_file, mlv_hdr, RT_HDR_BYTES) != RT_HDR_BYTES) return -3;
        w_fsize = RT_HDR_BYTES;
    }
    return 0;
}

static void rt_writer(void *unused)
{
    int wi = 0;
    for (;;)
    {
        if (ch[wi].state == CH_FULL)
        {
            uint32_t bytes = ch[wi].n * slot_bytes;
            int e = rt_w_split(bytes);
            if (e) { w_err = e; break; }
            uint32_t t = rt_us();
            int r = FIO_WriteFile(w_file, (void *)ch[wi].base, bytes);
            t = rt_us() - t;
            if (w_n < RT_MAXW) { wl[w_n].t_ms = (rt_us() - rt_t0) / 1000; wl[w_n].us = t; wl[w_n].bytes = bytes; }
            w_n++;
            w_us_sum += t; if (t < w_us_min) w_us_min = t; if (t > w_us_max) w_us_max = t;
            if (r != (int)bytes) { w_err = r ? r : -1; break; }
            w_fsize += bytes;
            w_bytes += bytes;
            w_part_frames += ch[wi].n;
            ch[wi].n = 0;
            ch[wi].state = CH_FREE;
            wi = (wi + 1) % nch;
            continue;
        }
        if (w_stop) break;
        take_semaphore(rt_wsem, 50);
    }
    w_done = 1;
}

/* ---- stage 2 lossless (fork v4.25 rt_x_put / rt_crx_task / rt_writer_crx, Copy source only) ----
 * Frame record in a staging buffer (all offsets 64-aligned, staging bases 4 KiB-aligned), exactly the fork's layout so
 * its crx2mlv.py converts the clip unchanged:
 *   VIDF header (32) + frameSpace 32 | CRXV header 192: 'CRXV', version 1, n entries, main header size, encode us,
 *   3 x 0, sizes[32] | CMP1 main header (padded to 64) | entries (mdat header + tile/plane chunks), each padded to 64.
 * A staging buffer is closed with a NULL block to a 4 KiB multiple, so every card write stays 4 KiB-aligned in the file.
 * The encoder's output is copied out with HPCopy (the CPU never reads the encoder's addresses), then freed before the
 * next encode starts (no pipelining: the fork's pipelined copy-out froze its R). */
#define RT_XSB_BYTES (8 * 1024 * 1024)  /* RP: shoot_malloc's largest contiguous piece is ~13-14.5 MB */
#define RT_XSB_MAX   6
static uint32_t x_sbb = RT_XSB_BYTES;  /* stage 4: staging buffer size of this run (4K: 12 MB) */
static int x_sbmax = RT_XSB_MAX;
#define RT_XRAW_CAP  (48 * 1024 * 1024) /* raw ring for a lossless clip (the compressor keeps up: the ring only bridges) */
#define RT_XRESERVE  4                  /* x 8 MB of shoot memory held while ML allocates, then freed: room for Canon's
                                         * encoder buffers (algsmgr asks the resource manager, message 0x45, per encode) */
#define RT_XPRIO     0x16               /* compressor: below capture (0x12), above the writer (0x1c) */
#define AL64(x) (((x) + 63) & ~63u)
enum { SB_FREE = 0, SB_FULL };
struct rt_sb { struct memSuite *suite; uint32_t base, len, nfr; volatile int state; };
static struct rt_sb xsb[RT_XSB_MAX];
static int nsb;
static struct semaphore *rt_xsem;
static volatile int x_stop, x_done;
static volatile uint32_t x_written, x_frames;
static uint64_t x_bytes, x_enc_sum, x_cp_sum;
static uint32_t x_enc_max, x_cp_max, x_free_max, x_wait_ms, x_max_used, x_hdr0[4];
static int x_enc_rc;
struct x_fr { uint32_t fn, bytes; uint16_t enc, cp, fr, wait; };   /* per compressed frame, us (65535 = more) */
static struct x_fr *x_fl;
static uint32_t x_fln;

static void rt_alloc_staging(void)
{
    nsb = 0; x_mem = 0;
    for (int i = 0; i < x_sbmax; i++)
    {
        struct memSuite *s = shoot_malloc_suite_contig(x_sbb + 4096);
        struct memChunk *c = s ? GetFirstChunkFromSuite(s) : 0;
        uint32_t sz = c ? (uint32_t)GetSizeOfMemoryChunk(c) : 0;
        if (s && sz < x_sbb + 4096) { shoot_free_suite(s); s = 0; }
        if (!s) break;
        uint32_t a = (uint32_t)GetMemoryAddressOfMemoryChunk(c);
        xsb[i].suite = s; xsb[i].base = ((uint32_t)UNCACHEABLE(a) + 4095) & ~4095u;
        xsb[i].len = xsb[i].nfr = 0; xsb[i].state = SB_FREE;
        rt_printf("lossless staging %d at %08x (chunk %08x, %d bytes)\n", i, xsb[i].base, a, sz);
        nsb++; x_mem += x_sbb;
    }
}

static void rt_free_staging(void)
{
    for (int i = 0; i < RT_XSB_MAX; i++) if (xsb[i].suite) shoot_free_suite(xsb[i].suite);
    memset(xsb, 0, sizeof(xsb));
    nsb = 0; x_mem = 0;
}

/* shoot memory held aside while ML allocates (RT_XRESERVE x 8 MB), freed before the first encode */
static struct memSuite *x_res[RT_XRESERVE];
static int rt_x_reserve(void)
{
    int n = 0;
    for (int i = 0; i < RT_XRESERVE; i++) if ((x_res[i] = shoot_malloc_suite_contig(RT_XSB_BYTES))) n++;
    return n;
}
static void rt_x_unreserve(void)
{
    for (int i = 0; i < RT_XRESERVE; i++) if (x_res[i]) { shoot_free_suite(x_res[i]); x_res[i] = 0; }
}

/* how much shoot memory could still be had, in 4 MB contiguous pieces (taken and freed at once); max 48 */
static int rt_x_probe(void)
{
    struct memSuite *s[48]; int n = 0;
    for (; n < 48; n++) if (!(s[n] = shoot_malloc_suite_contig(4 * 1024 * 1024))) break;
    for (int i = 0; i < n; i++) shoot_free_suite(s[i]);
    return n;
}

/* record size of result hd (0 = bad result); *n_out entries, *pay payload bytes (header + entries, real sizes) */
static uint32_t rt_x_need(uint32_t *hd, uint32_t *n_out, uint32_t *pay)
{
    uint32_t ha = 0, hs = 0, n = 0, *ea = 0, *es = 0;
    if (crx_rp_parts(hd, &ha, &hs, &n, &ea, &es)) return 0;
    uint32_t need = 64 + 192 + AL64(hs), p = 0;
    for (uint32_t i = 0; i < n; i++) { need += AL64(es[i]); p += es[i]; }
    if (n_out) *n_out = n;
    if (pay) *pay = p;
    return need;
}

/* one CRXV record for result hd (encoded in enc_us, VIDF fields from *pv) at dst (room bytes). Returns the record size,
 * -11 bad result, -12 no room (nothing written), -13 HPCopy failed. *cp = copy-out time, us */
static int rt_x_stage(uint32_t *hd, uint32_t enc_us, const struct rt_vidf *pv, uint32_t dst, uint32_t room, uint32_t *cp)
{
    uint32_t ha = 0, hs = 0, n = 0, *ea = 0, *es = 0;
    uint32_t need = rt_x_need(hd, 0, 0);
    if (!need || crx_rp_parts(hd, &ha, &hs, &n, &ea, &es)) return -11;
    if (need > room) return -12;
    struct rt_vidf v = *pv;
    memcpy(v.type, "VIDF", 4); v.size = need; v.space = 32;
    memset((void *)dst, 0, 64 + 192);
    memcpy((void *)dst, &v, sizeof(v));
    uint32_t *xh = (uint32_t *)(dst + 64);
    xh[0] = 0x56585243; xh[1] = 1; xh[2] = n; xh[3] = hs; xh[4] = enc_us;   /* 'CRXV' */
    for (uint32_t i = 0; i < n; i++) xh[8 + i] = es[i];
    uint32_t o = dst + 64 + 192, t = rt_us();
    int r = crx_rp_copy(o, ha, AL64(hs));
    o += AL64(hs);
    for (uint32_t i = 0; i < n && !r; i++) if (es[i]) { r = crx_rp_copy(o, ea[i], AL64(es[i])); o += AL64(es[i]); }
    if (cp) *cp = rt_us() - t;
    return r ? -13 : (int)need;
}

/* NULL block from pos up to the next 4 KiB multiple (>= 16 bytes); returns the padded length */
static uint32_t rt_x_pad(uint32_t base, uint32_t pos)
{
    uint32_t end = (pos + 4095) & ~4095u;
    if (end != pos && end - pos < 16) end += 4096;
    if (end != pos)
    {
        struct rt_blk n = { { 'N', 'U', 'L', 'L' }, end - pos, 0 };
        memcpy((void *)(base + pos), &n, sizeof(n));
    }
    return end;
}

static void rt_x_close(int si, uint32_t pos, uint32_t nfr)
{
    xsb[si].len = rt_x_pad(xsb[si].base, pos); xsb[si].nfr = nfr;
    RT_DMB();
    xsb[si].state = SB_FULL;
    give_semaphore(rt_wsem);
}

/* encode the frame copied at src (VIDF fields in *pv), stage it, free it. 0 = ok, else a w_err code */
static int rt_x_frame(uint32_t src, struct rt_vidf *pv, int *psi, uint32_t *ppos, uint32_t *pnfr)
{
    uint32_t b0 = crx_rp_mgr_field(0x108), b1 = crx_rp_mgr_field(0x10C), us = 0, wt = 0, n = 0, pay = 0, cp = 0;
    int rc = 0;
    uint32_t *hd = crx_rp_encode(c_cw, c_ch, c_bpp, src, c_cw, X_ENC_MS, &us, &rc);
    if (!hd) { x_enc_rc = rc ? rc : -1; return -10; }      /* refused, or no callback in 2 s: stop using the encoder */
    uint32_t need = rt_x_need(hd, &n, &pay);
    if (!need) { crx_rp_free(hd, b0, b1); return -11; }
    if (need + 4096 + 16 > x_sbb) { crx_rp_free(hd, b0, b1); return -12; }
    if (*ppos + need + 4096 + 16 > x_sbb)            /* this staging buffer is full: hand it to the writer */
    {
        rt_x_close(*psi, *ppos, *pnfr);
        *psi = (*psi + 1) % nsb; *ppos = 0; *pnfr = 0;
        uint32_t t = get_ms_clock();
        while (xsb[*psi].state != SB_FREE && !w_err) take_semaphore(rt_xsem, 50);
        wt = get_ms_clock() - t;
        x_wait_ms += wt;
        if (w_err) { crx_rp_free(hd, b0, b1); return w_err; }
    }
    uint32_t b = xsb[*psi].base + *ppos;
    int r = rt_x_stage(hd, us, pv, b, x_sbb - *ppos, &cp);
    if (r > 0 && !x_frames) memcpy(x_hdr0, (void *)(b + 64 + 192), 16);   /* CMP1 start (staged copy), logged at the end */
    uint32_t fu = crx_rp_free(hd, b0, b1);
    if (r < 0) return r;
    *ppos += r; (*pnfr)++;
    x_frames++; x_bytes += pay;
    x_enc_sum += us; if (us > x_enc_max) x_enc_max = us;
    x_cp_sum += cp; if (cp > x_cp_max) x_cp_max = cp;
    if (fu > x_free_max) x_free_max = fu;
    if (x_fl)                                               /* stage 3: ring (the last RT_MAXFR frames) */
    {
        struct x_fr *e = &x_fl[x_fln % RT_MAXFR];
        x_fln++;
        e->fn = pv->frame; e->bytes = pay; e->enc = MIN(us, 65535); e->cp = MIN(cp, 65535);
        e->fr = MIN(fu, 65535); e->wait = MIN(wt, 65535);
    }
    if (fu >= 500000) return -14;                           /* no free callback: encoder state unknown, stop */
    return 0;
}

/* compressor: raw chunks (filled by the capture task) -> staging buffers, in ring order */
static void rt_crx_task(void *unused)
{
    int ri = 0, si = 0;
    uint32_t pos = 0, nfr_sb = 0;
    for (;;)
    {
        if (w_err) break;
        if (ch[ri].state != CH_FULL)
        {
            if (x_stop) break;
            take_semaphore(rt_xsem, 50);
            continue;
        }
        for (int s = 0; s < ch[ri].n && !w_err; s++)
        {
            uint32_t slot = ch[ri].base + s * slot_bytes;
            struct rt_vidf v;
            memcpy(&v, (void *)slot, sizeof(v));    /* frame number / timestamp / crop from the capture's VIDF */
            int e = rt_x_frame(slot + slot_pre, &v, &si, &pos, &nfr_sb);
            if (e) { w_err = e; break; }
        }
        int used = 0;
        for (int i = 0; i < nch; i++) if (ch[i].state != CH_FREE) used += ch[i].n;
        if ((uint32_t)used > x_max_used) x_max_used = used;
        ch[ri].n = 0;
        RT_DMB();
        ch[ri].state = CH_FREE;                     /* the raw slots can take new frames */
        ri = (ri + 1) % nch;
    }
    if (pos) rt_x_close(si, pos, nfr_sb);           /* also after an encoder error: the frames already staged are valid */
    x_done = 1;
    give_semaphore(rt_wsem);
}

/* writer of a lossless clip: full staging buffers, in ring order */
static void rt_writer_crx(void *unused)
{
    int wi = 0;
    for (;;)
    {
        if (nsb && xsb[wi].state == SB_FULL)
        {
            uint32_t bytes = xsb[wi].len;
            int e = rt_w_split(bytes);
            if (e) { w_err = e; break; }
            uint32_t t = rt_us();
            int r = FIO_WriteFile(w_file, (void *)xsb[wi].base, bytes);
            t = rt_us() - t;
            if (w_n < RT_MAXW) { wl[w_n].t_ms = (rt_us() - rt_t0) / 1000; wl[w_n].us = t; wl[w_n].bytes = bytes; }
            w_n++;
            w_us_sum += t; if (t < w_us_min) w_us_min = t; if (t > w_us_max) w_us_max = t;
            if (r != (int)bytes) { w_err = r ? r : -1; break; }
            w_fsize += bytes;
            w_bytes += bytes;
            w_part_frames += xsb[wi].nfr;
            x_written += xsb[wi].nfr;
            xsb[wi].len = xsb[wi].nfr = 0;
            RT_DMB();
            xsb[wi].state = SB_FREE;
            give_semaphore(rt_xsem);
            wi = (wi + 1) % nsb;
            continue;
        }
        if (w_stop && x_done) break;
        take_semaphore(rt_wsem, 50);
    }
    w_done = 1;
    give_semaphore(rt_xsem);
}

/* ---- capture (fork v13 rt_frame / rt_capture_irq / rt_capture_timer) ---- */
struct rt_frame { uint32_t t_us; uint16_t dma_us; uint8_t lat; uint8_t flags; };   /* lat: 0.1 ms, 255 = >= 25.5 ms */
struct rt_tl { uint32_t t_ms, frames, drops, mb_written; uint16_t used, sb; };   /* stage 3: 32-bit (long clips) */
static struct rt_frame *fl;
static struct rt_tl *tl;
static int c_mode, c_dur_s;
static uint32_t c_est;
static int nfr, frames, drops, dups, missed, late, tears, topchg, botchg, torn, ntl, irq_timeouts;
static int cur, next_fill, first_drop_ms, c_abort;
static uint32_t first_t, next_tl, max_used, dmax, dsum, last_rec_bot, t_last_ev;
static uint32_t tl_ms0, tl_step = 250, c_td_prev;   /* stage 3: timeline in ms (next_tl too), 64-bit clip time */
static uint64_t c_ts64;
static volatile int c_done;
static struct semaphore *rt_csem;
static char c_stop_why[48];

static void rt_timeline(uint32_t now)
{
    if (!first_t || ntl >= RT_MAXTL) return;
    uint32_t t = get_ms_clock() - tl_ms0;
    if (t < next_tl) return;
    int used = 0, sb = 0;
    for (int i = 0; i < nch; i++) if (ch[i].state != CH_FREE) used += ch[i].n;
    for (int i = 0; i < nsb; i++) if (xsb[i].state != SB_FREE) sb++;
    tl[ntl].t_ms = t; tl[ntl].frames = frames; tl[ntl].drops = drops;
    tl[ntl].used = used; tl[ntl].sb = sb; tl[ntl].mb_written = (uint32_t)(w_bytes >> 20); ntl++;
    next_tl += tl_step;
}

static int rt_frame(uint32_t td, uint32_t lat_us, int flags, uint32_t top_ref, uint32_t bot_ref)
{
    if (!first_t) { first_t = td; next_tl = 0; tl_ms0 = get_ms_clock(); c_ts64 = 0; }
    else c_ts64 += td - c_td_prev;                  /* stage 3: 64-bit clip time (the us clock wraps at 71 min) */
    c_td_prev = td;
    uint32_t us = 0;
    if (frames && bot_ref == last_rec_bot)
    {
        flags |= F_DUP; dups++;
    }
    else
    {
        uint32_t dst = 0;
        if (cur < 0 && ch[next_fill].state == CH_FREE) { cur = next_fill; ch[cur].n = 0; ch[cur].state = CH_FILL; }
        if (cur >= 0) dst = ch[cur].base + ch[cur].n * slot_bytes;
        if (!dst)
        {
            flags |= F_DROP; drops++;
            if (first_drop_ms < 0) first_drop_ms = (td - first_t) / 1000;
        }
        else
        {
            uint32_t top0 = rt_probe(r_top);
            if (top0 != top_ref) { flags |= F_TEAR; tears++; }
            if (c_mlv) rt_mlv_slot(dst, nfr, c_ts64);
            if (rt_copy_rows(c_src, dst + slot_pre, c_ch, &us))
            {
                rt_printf("!! EDMAC timeout at frame %d, stopping\n", nfr);
                snprintf(c_stop_why, sizeof(c_stop_why), "DMA timeout");
                rt_fail();
                return -1;
            }
            if (rt_probe(r_top) != top0) { flags |= F_TOPCHG; topchg++; }
            if (rt_probe(r_bot) != bot_ref) { flags |= F_BOTCHG; botchg++; }
            if (flags & (F_TEAR | F_BOTCHG)) torn++;
            frames++; dsum += us; if (us > dmax) dmax = us;
            last_rec_bot = bot_ref;
            if (++ch[cur].n == ch[cur].cap)
            {
                ch[cur].state = CH_FULL;
                give_semaphore(c_crx ? rt_xsem : rt_wsem);   /* stage 2: lossless: the compressor first */
                next_fill = (cur + 1) % nch;
                cur = -1;
            }
        }
    }
    if (flags & F_LATE) late++;
    {                                               /* stage 3: ring (the test never passes RT_MAXFR) */
        struct rt_frame *e = &fl[nfr % RT_MAXFR];
        e->t_us = td - first_t; e->dma_us = MIN(us, 65535);
        e->lat = MIN(lat_us / 100, 255); e->flags = flags;
    }
    nfr++;
    int used = 0;
    for (int i = 0; i < nch; i++) if (ch[i].state != CH_FREE) used += ch[i].n;
    if ((uint32_t)used > max_used) max_used = used;
    return 0;
}

/* common stop conditions; 1 = stop */
static int rt_should_stop(uint32_t now)
{
    if (c_video && rv_stop_req) { snprintf(c_stop_why, sizeof(c_stop_why), "by user"); return 1; }
    if (c_video && !rv_full_pol && drops)
    {
        rt_printf("buffer full: frame %d dropped at %d ms, clip stopped (Buffer full = Stop clip)\n", nfr - 1, first_drop_ms);
        snprintf(c_stop_why, sizeof(c_stop_why), "buffer full");
        return 1;
    }
    if (c_dur_s > 0 && first_t && now - first_t > (uint32_t)c_dur_s * 1000000) return 1;
    if (w_err) { rt_printf("%s error %d, stopping\n", w_err <= -10 && w_err >= -14 ? "compressor" : "writer", w_err); snprintf(c_stop_why, sizeof(c_stop_why), "write error %d", w_err); return 1; }
    if (rt_card_low()) { rt_printf("card nearly full (%d MB written), stopping\n", (uint32_t)(w_bytes >> 20)); snprintf(c_stop_why, sizeof(c_stop_why), "card full"); return 1; }
    if (lv_movie_select != LVMS_ENABLE_MOVIE) { rt_printf("left movie mode, stopping\n"); snprintf(c_stop_why, sizeof(c_stop_why), "left movie mode"); return 1; }
    return 0;
}

/* stage 4.1, Keep frames = "1 of 2 > 4": slow down to 1 of c_skip_slow when the buffer is nearly full (lossless: all but
 * one staging buffer full, or the raw ring all but one slot; uncompressed: raw ring 3/4 full), back to 1 of c_skip0 when
 * it has drained (lossless: at most one staging buffer and no raw slot in use; uncompressed: 1/4). Called by the capture
 * task before each frame event. */
static void rt_adapt(void)
{
    if (!c_skip_slow) return;
    int used = 0, tot = rt_total_slots(), sb = 0;
    for (int i = 0; i < nch; i++) if (ch[i].state != CH_FREE) used += ch[i].n;
    for (int i = 0; i < nsb; i++) if (xsb[i].state != SB_FREE) sb++;
    int full, empty;
    if (c_crx) { full = sb >= nsb - 1 || used >= tot - 1; empty = sb <= 1 && used == 0; }
    else       { full = used * 4 >= tot * 3; empty = used * 4 <= tot; }
    int to = 0;
    if (c_skip == c_skip0 && full) to = c_skip_slow;
    else if (c_skip == c_skip_slow && empty) to = c_skip0;
    if (!to) return;
    c_skip = to;
    if (ad_n < RT_ADMAX) ad_ms[ad_n] = (first_t ? (rt_us() - first_t) / 1000 : 0) << 4 | (to & 15);
    ad_n++;
}

static void rt_capture_irq(void)
{
    uint32_t n_last, n, t, top, bot;
    rt_drain(rt_fsem);
    rt_irq_snapshot(&n_last, &t, &top, &bot);
    irq_armed = 1;
    int first = 1, to = 0;
    for (;;)
    {
        uint32_t now = rt_us();
        if (rt_should_stop(now)) break;
        rt_timeline(now);
        if (take_semaphore(rt_fsem, 200))
        {
            irq_timeouts++;
            if (++to >= 5) { rt_printf("no frame IRQ for 1 s, stopping\n"); snprintf(c_stop_why, sizeof(c_stop_why), "no frame IRQ"); break; }
            continue;
        }
        to = 0;
        if (rt_irq_snapshot(&n, &t, &top, &bot)) continue;
        if (n == n_last) continue;                  /* extra semaphore count for an IRQ already handled */
        if (!first) missed += n - n_last - 1;
        first = 0;
        n_last = n;
        uint32_t lat = d20(RT_DMA_TIMER(), t);
        uint32_t td = rt_us() - lat;
        t_last_ev = td;
        rt_adapt();
        if (c_evn++ % c_skip) continue;            /* stage 4: 1 frame of N */
        if (rt_frame(td, lat, 0, top, bot)) { c_abort = 1; break; }
    }
    irq_armed = 0;
}

static void rt_capture_timer(uint32_t est)
{
    uint32_t prevb = rt_probe_stable(r_bot), top_same = rt_probe(r_top), t_prev = 0, t0 = rt_us();
    int after_wake = 0;
    for (;;)
    {
        uint32_t now = rt_us();
        if (rt_should_stop(now)) break;
        if (now - (t_prev ? t_prev : t0) > 1000000) { rt_printf("no new frame for 1 s, stopping\n"); snprintf(c_stop_why, sizeof(c_stop_why), "no new frame"); break; }
        rt_timeline(now);

        /* block until 3 ms before the next frame is due */
        if (t_prev && !after_wake)
        {
            int32_t rem = (int32_t)(t_prev + est - 3000 - now);
            if (rem > 200)
            {
                rt_drain(rt_fsem);
                if (SetHPTimerAfterNow(rem, rt_hpt_wake, rt_hpt_wake, 0) & 1) msleep(MAX(rem / 1000, 1));
                else take_semaphore(rt_fsem, 200);
                after_wake = 1;
                continue;
            }
        }
        /* poll, at most 8 ms at a time, so this high-priority task never spins for long */
        uint32_t spin0 = rt_us(), t_same = spin0;
        int changed = 0, first_poll = 1;
        while (rt_us() - spin0 < 8000)
        {
            uint32_t vb = rt_probe(r_bot), vt = rt_probe(r_top);
            if (vb != prevb) { changed = 1; break; }
            top_same = vt; first_poll = 0; t_same = rt_us();
        }
        if (!changed)
        {
            after_wake = 0;
            rt_drain(rt_fsem);
            if (SetHPTimerAfterNow(1000, rt_hpt_wake, rt_hpt_wake, 0) & 1) msleep(1);
            else take_semaphore(rt_fsem, 20);
            continue;
        }
        prevb = rt_probe_stable(r_bot);
        uint32_t td = rt_us();
        int flags = (after_wake && first_poll) ? F_LATE : 0;
        if (t_prev)
        {
            uint32_t d = td - t_prev, k = (d + est / 2) / est;
            if (k >= 1)
            {
                missed += k - 1;
                int32_t err = (int32_t)(d / k) - (int32_t)est;
                if (err > -(int32_t)est / 10 && err < (int32_t)est / 10) est += err / 8;
            }
        }
        t_prev = td;
        t_last_ev = td;
        after_wake = 0;
        uint32_t lat = (flags & F_LATE) ? 25500 : td - t_same;
        rt_adapt();
        if (c_evn++ % c_skip) { top_same = rt_probe(r_top); continue; }   /* stage 4: 1 frame of N */
        if (rt_frame(td, lat, flags, (flags & F_LATE) ? rt_probe(r_top) : top_same, prevb)) { c_abort = 1; break; }
        top_same = rt_probe(r_top);
    }
    c_est = est;
}

static void rt_capture_task(void *unused)
{
    if (c_mode == SYNC_IRQ) rt_capture_irq();
    else rt_capture_timer(c_est);
    c_done = 1;
    give_semaphore(rt_csem);
}

/* ---- the run ---- */
static int rt_wait_lv(int ms)
{
    /* ML menu closed, then lv on for 500 ms in a row (lv drops to 0 for 0.1-3 s when the menu closes) */
    uint32_t t0 = get_ms_clock(), ok0 = 0;
    while (get_ms_clock() - t0 < (uint32_t)ms)
    {
        if (!gui_menu_shown() && lv) { if (!ok0) ok0 = get_ms_clock(); else if (get_ms_clock() - ok0 >= 500) return 0; }
        else ok0 = 0;
        msleep(50);
    }
    return -1;
}

/* ---- keep Canon awake during a run (stage 2.1). Test 10: LiveView restarted ~60 s after the last button Canon saw
 * (power saving: display off); keys pressed in ML's menu don't reach Canon's idle timer. ML's powersave_prolong() is a
 * no-op on this port (prop_request_change writes disabled), so this calls Canon's _prop_request_change directly with
 * PROP_ICU_AUTO_POWEROFF = 3 (AUTO_POWEROFF_PROLONG, "as if a button was pressed"), the call ML's installer.c makes on
 * every camera. A timer reset only: nothing to restore. ---- */
extern void _prop_request_change(unsigned property, const void *addr, size_t len);
static volatile int rt_awake_on;
static volatile uint32_t rt_awake_calls;
static void rt_prolong(void)
{
    static int v = 3;                   /* static: Canon may read it after the call returns */
    v = 3;
    _prop_request_change(0x80030024, &v, 4);
    rt_awake_calls++;
}
static void rt_awake_task(void *unused)
{
    for (int n = 0; rt_awake_on; n++)
    {
        if (n % 50 == 0) rt_prolong(); /* every 5 s */
        msleep(100);
    }
}

/* ---- stage 3: on-screen feedback (bmp_printf from the run task, priority 0x1e: below capture / compressor / writer) ---- */
#define RV_X 16
#define RV_Y 44
static uint64_t rv_wb_prev;
static uint32_t rv_wt_prev, rv_rate10;
static int rv_drawn;

static void rv_clear(void)
{
    if (rv_drawn && !gui_menu_shown()) bmp_fill(COLOR_EMPTY, RV_X, RV_Y, 440, 34);
    rv_drawn = 0;
}

static void rv_draw(void)
{
    if (gui_menu_shown()) return;
    uint32_t fnt = FONT(FONT_MED, COLOR_WHITE, COLOR_BLACK);
    if (rv_state == RV_SETUP || rv_state == RV_STOP)
    {
        bmp_printf(FONT(FONT_MED, COLOR_YELLOW, COLOR_BLACK), RV_X, RV_Y, rv_state == RV_SETUP ? "RAW: starting...   " : "RAW: saving...     ");
        rv_drawn = 1;
        return;
    }
    if (rv_state != RV_REC) return;
    uint32_t now = get_ms_clock(), el = (now - rv_t0_ms) / 1000;
    if (now - rv_wt_prev >= 2000)
    {
        uint64_t wb = w_bytes;
        rv_rate10 = (uint32_t)(((wb - rv_wb_prev) * 10000ULL / (now - rv_wt_prev)) >> 20);
        rv_wb_prev = wb; rv_wt_prev = now;
    }
    int used = 0, tot = rt_total_slots(), sb = 0;
    for (int i = 0; i < nch; i++) if (ch[i].state != CH_FREE) used += ch[i].n;
    for (int i = 0; i < nsb; i++) if (xsb[i].state != SB_FREE) sb++;
    int pct = tot ? used * 100 / tot : 0;
    if (nsb && sb * 100 / nsb > pct) pct = sb * 100 / nsb;
    fill_circle(RV_X + 9, RV_Y + 14, 7, COLOR_RED);
    bmp_printf(pct >= 50 ? FONT(FONT_MED, COLOR_RED, COLOR_BLACK) : fnt, RV_X + 22, RV_Y, "RAW %02d:%02d  buf %2d%%  %d.%d MB/s ",
               el / 60, el % 60, pct, rv_rate10 / 10, rv_rate10 % 10);
    rv_drawn = 1;
}

/* ML/Mddthhmm.MLV: t = '-', then A..Z if that minute already has a clip (no %c on this port) */
static void rv_name_clip(void)
{
    static const char sep[] = "-ABCDEFGHIJKLMNOPQRSTUVWXYZ";
    struct tm now;
    memset(&now, 0, sizeof(now));
    LoadCalendarFromRTC(&now);
    for (int i = 0; i < (int)sizeof(sep) - 1; i++)
    {
        char t[2] = { sep[i], 0 }, n[32];
        snprintf(rv_clip, sizeof(rv_clip), "M%02d%s%02d%02d", now.tm_mday, t, now.tm_hour, now.tm_min);
        snprintf(n, sizeof(n), "ML/%s.MLV", rv_clip);
        if (!is_file(n)) return;
    }
}

static void rt_task(void *unused)
{
    int lv_raw = 0, mode = -1;
    uint32_t t_start = get_ms_clock();
    rt_logbuf = malloc(RT_LOGLEN);
    fl = malloc(sizeof(*fl) * RT_MAXFR);
    wl = malloc(sizeof(*wl) * RT_MAXW);
    tl = malloc(sizeof(*tl) * RT_MAXTL);
    smp = malloc(sizeof(*smp) * RT_NSMP);
    if (!irq_log) irq_log = malloc(sizeof(*irq_log) * RT_MAXIRQ);
    rt_loglen = 0; rt_logname[0] = 0;
    w_file = 0; w_done = 1; nch = 0; hook_on = 0; pk_applied = 0; c_done = 1; mem_total = 0;
    c_stop_why[0] = 0;
    c_crx = 0; x_done = 1; nsb = 0; x_mem = 0; x_fln = 0;   /* stage 2 */
    rt_awake_calls = 0;
    if (!rt_awake_on) { rt_awake_on = 1; task_create("rr_awake", 0x1e, 0x1000, rt_awake_task, 0); }
    int x_began = 0;
    if (!rt_logbuf || !fl || !wl || !tl || !irq_log || !smp) { snprintf(rt_last, sizeof(rt_last), "out of memory (ML heap)"); goto out; }
    if (!rt_dsem) rt_dsem = create_named_semaphore("rr_dma", SEM_CREATE_LOCKED);
    if (!rt_wsem) rt_wsem = create_named_semaphore("rr_wr", SEM_CREATE_LOCKED);
    if (!rt_fsem) rt_fsem = create_named_semaphore("rr_frm", SEM_CREATE_LOCKED);
    if (!rt_csem) rt_csem = create_named_semaphore("rr_cap", SEM_CREATE_LOCKED);

    if (c_video && gui_menu_shown()) gui_stop_menu();   /* stage 3: started from the menu (Start/Stop or REC there) */
    int lvw = rt_wait_lv(8000);
    if (c_video) rv_draw();
    FIO_CreateDirectory("ML/LOGS");
    if (c_video)
    {   /* stage 3: clip name from the clock, log ML/LOGS/RAWVnn.TXT (first free; 99 is appended to when all are taken) */
        rv_name_clip();
        for (rt_run_id = 0; rt_run_id < 99; rt_run_id++)
        {
            char n[40];
            snprintf(n, sizeof(n), "ML/LOGS/RAWV%02d.TXT", rt_run_id);
            if (!is_file(n)) break;
        }
        snprintf(rt_logname, sizeof(rt_logname), "ML/LOGS/RAWV%02d.TXT", rt_run_id);
    }
    else
    {
        for (rt_run_id = 0; rt_run_id < 99; rt_run_id++)
        {
            char n[40], m[32], b[32];
            snprintf(n, sizeof(n), "ML/LOGS/RREC%02d.TXT", rt_run_id);
            snprintf(m, sizeof(m), "ML/RT%02d.MLV", rt_run_id); snprintf(b, sizeof(b), "ML/RT%02d.BIN", rt_run_id);
            if (!is_file(n) && !is_file(m) && !is_file(b)) break;
        }
        snprintf(rt_logname, sizeof(rt_logname), "ML/LOGS/RREC%02d.TXT", rt_run_id);
    }

    if (rt_crop_sel < 0 || rt_crop_sel >= COUNT(rt_crop_wh)) rt_crop_sel = CROP_1080;
    if (rt_fmt_sel < 0 || rt_fmt_sel > FMT_BIN14) rt_fmt_sel = FMT_BIN14;
    if (rt_dur_sel < 0 || rt_dur_sel >= COUNT(rt_dur_s)) rt_dur_sel = 1;
    if (rt_sync_sel < 0 || rt_sync_sel > SYNC_TIMER) rt_sync_sel = SYNC_AUTO;
    if (rv_frame < 0 || rv_frame > 1) rv_frame = 0;
    if (rv_bpp_sel < 0 || rv_bpp_sel > 2) rv_bpp_sel = 0;
    if (rv_comp < 0 || rv_comp > 1) rv_comp = 0;
    int full;
    uint32_t crop_w, crop_h;
    int dur_s;
    const char *fmt_name;
    if (c_video)
    {   /* stage 3: video settings; always MLV, auto sync, no duration */
        full = rv_frame == 1;
        crop_w = full ? 0 : 1920; crop_h = full ? 0 : 1080;
        dur_s = 0;
        c_bpp = rv_bpp_val[rv_bpp_sel];
        c_crx = rv_comp == 0;
        c_mlv = 1;
        fmt_name = c_crx ? "MLV lossless" : "MLV uncompressed";
    }
    else
    {
        full = rt_crop_sel == CROP_FULL;
        crop_w = rt_crop_wh[rt_crop_sel][0]; crop_h = rt_crop_wh[rt_crop_sel][1];
        dur_s = rt_dur_s[rt_dur_sel];
        c_mlv = rt_fmt_sel != FMT_BIN14;
        c_bpp = rt_fmt_bpp[rt_fmt_sel];
        c_crx = rt_crx_sel ? 1 : 0;     /* stage 2: lossless always writes MLV (BIN 14-bit -> MLV 14-bit lossless) */
        if (c_crx) c_mlv = 1;
        fmt_name = rt_fmt_name[rt_fmt_sel];
    }
    tl_step = c_video ? 10000 : 250;
    c_free0 = (uint64_t)get_free_space_32k(get_shooting_card()) * 32768;
    {
        struct tm now;
        memset(&now, 0, sizeof(now));
        LoadCalendarFromRTC(&now);
        if (c_video)
            rt_printf("=== RAW video (RP) " RR_VER ", build %s, clip ML/%s.MLV, log %d, %04d-%02d-%02d %02d:%02d:%02d\n", build_version,
                      rv_clip, rt_run_id, now.tm_year + 1900, now.tm_mon + 1, now.tm_mday, now.tm_hour, now.tm_min, now.tm_sec);
        else
            rt_printf("=== RAW rec test (RP) " RR_VER ", build %s, run %d, %04d-%02d-%02d %02d:%02d:%02d\n", build_version, rt_run_id,
                      now.tm_year + 1900, now.tm_mon + 1, now.tm_mday, now.tm_hour, now.tm_min, now.tm_sec);
    }
    if (c_video)
        rt_printf("settings: framing %s, %d-bit, %s, buffer full = %s, trigger %d (code %x); t=%d ms, LV wait %s (%d ms), lv=%d "
                  "lv_movie_select=%d gui_state=%d, card free %d MB\n", full ? "open gate 2128x1180" : "1920x1080", c_bpp, fmt_name,
                  rv_full_pol ? "skip frames" : "stop", rv_trig, rv_code, get_ms_clock(), lvw ? "TIMED OUT" : "ok",
                  get_ms_clock() - t_start, lv ? 1 : 0, lv_movie_select, gui_state, (uint32_t)(c_free0 >> 20));
    else
    {
        rt_printf("settings: crop %s, %d s, format %s, sync %s; t=%d ms, LV wait %s (%d ms), lv=%d lv_movie_select=%d "
                  "shooting_mode=%d gui_state=%d, card free %d MB\n", full ? "full frame" : rt_crop_sel == CROP_1080 ? "1920x1080" : "1920x800",
                  dur_s, rt_fmt_name[rt_fmt_sel], rt_sync_name[rt_sync_sel], get_ms_clock(), lvw ? "TIMED OUT" : "ok",
                  get_ms_clock() - t_start, lv ? 1 : 0, lv_movie_select, shooting_mode, gui_state, (uint32_t)(c_free0 >> 20));
        rt_printf("note: Canon's own REC state can't be read on this port: don't press REC during the test\n");
    }
    rt_printf("compression: %s\n", c_crx ? "LOSSLESS (Canon CRX, Copy source; pack unit in Canon's bit order; MLV video class 0x1001)" : "off");
    rt_flush();
    if (lv_movie_select != LVMS_ENABLE_MOVIE)
    {
        rt_printf("not in movie mode (lv_movie_select %d, needs %d): not recording\n", lv_movie_select, LVMS_ENABLE_MOVIE);
        snprintf(rt_last, sizeof(rt_last), "needs movie mode");
        goto done;
    }
    if (lvw && c_video)
    {
        rt_printf("no LiveView after 8 s (lv %d, gui_state %d): not recording\n", lv ? 1 : 0, gui_state);
        snprintf(rt_last, sizeof(rt_last), "no LiveView (close Canon's menus)");
        goto done;
    }
    if (lvw) rt_printf("!! LiveView not confirmed (lv %d): trying anyway\n", lv ? 1 : 0);

    /* HPTimer self-check: one 2 ms timer */
    {
        rt_drain(rt_fsem);
        hpt_fired = 0;
        uint32_t t0 = RT_DMA_TIMER();
        int r = SetHPTimerAfterNow(2000, rt_hpt_chk, rt_hpt_chk, 0);
        int w = (r & 1) ? -1 : take_semaphore(rt_fsem, 100);
        uint32_t d = hpt_fired ? d20(hpt_fired, t0) : 0;
        hpt_ok = !(r & 1) && !w && d >= 1500 && d < 20000;
        rt_printf("HPTimer check: returned %d, %s after %d us (DIGIC timer) -> %s\n", r, w ? "did NOT fire" : "fired", d,
                  hpt_ok ? "ok" : "unusable");
    }

    int st = rt_lock();
    rt_printf("resource lock {0x100AD, 0x100BB}: %d (%s)\n", st, st == 0 ? "locked" : st == 0x1F ? "BUSY" : "error");
    if (st) { snprintf(rt_last, sizeof(rt_last), "copy engine busy (%d)", st); goto done; }

    rt_printf("before tap: Mem1Path on %d, w/h %dx%d, +0x50 %d, lv_save_raw flags %08x %08x\n", MEM(RT_PATH + 0x40),
              MEM(RT_PATH + 0x10), MEM(RT_PATH + 0x14), MEM(RT_PATH + 0x50), MEM(0x18140), MEM(0x18144));
    if (!MEM(RT_PATH + 0x40))
    {
        call("lv_save_raw", 1);
        lv_raw = 1;
    }
    {
        uint32_t t0 = get_ms_clock();
        while (get_ms_clock() - t0 < 3000 && !(MEM(RT_PATH + 0x40) && MEM(RT_PATH + 0x10) && MEM(RT_PATH + 0x58))) msleep(50);
        msleep(500);
        rt_printf("raw tap %s (%s by this run) after %d ms\n", MEM(RT_PATH + 0x40) ? "on" : "OFF", lv_raw ? "turned on" : "already on",
                  get_ms_clock() - t0);
    }
    m1_w = MEM(RT_PATH + 0x10); m1_h = MEM(RT_PATH + 0x14);
    uint32_t a = MEM(RT_PATH + 0x58);
    rt_printf("M1 path: mode %d, alt %d, width src %dx%d, w/h %dx%d, buffer %08x, pack cfg {%d,%d,%d,%d,%d}, unit reg %08x\n", MEM(RT_PATH),
              MEM(RT_PATH + 0x28), MEM(RT_PATH + 0x18), MEM(RT_PATH + 0x1c), m1_w, m1_h, a, MEM(RT_PATH + 0x64),
              MEM(RT_PATH + 0x68), MEM(RT_PATH + 0x6C), MEM(RT_PATH + 0x70), MEM(RT_PATH + 0x74), MEM(RT_PACK_REG));
    c_4k = m1_w == RR_4K_W && m1_h == RR_4K_H;
    c_obl = c_4k ? RR_4K_OBL : RR_OB_LEFT; c_obt = c_4k ? RR_4K_OBT : RR_OB_TOP;
    if (!(c_4k || (m1_w == RR_FHD_W && m1_h == RR_FHD_H)) || !a || MEM(RT_PATH + 0x6C) != 2)
    {
        rt_printf("raw frame %dx%d (pack f2 %d) is not Canon's FHD 2128x1208 or 4K 3728x2052 14-bit: not recording\n", m1_w, m1_h, MEM(RT_PATH + 0x6C));
        snprintf(rt_last, sizeof(rt_last), "needs FHD or 4K (raw %dx%d)", m1_w, m1_h);
        goto done;
    }
    if (c_4k && c_mlv && c_bpp == 12)
    {
        rt_printf("4K at 12-bit: no width field gives 3728 x 12 / 8 bytes per line: use 10 or 14-bit\n");
        snprintf(rt_last, sizeof(rt_last), "4K: 10 or 14-bit only");
        goto done;
    }
    if (c_4k) full = 1;                 /* stage 4: the whole 4K frame, whole lines from the first active row */
    c_skip = rv_skip == RV_SKIP_ADAPT ? 2 : rv_skip <= 0 ? (c_4k ? 4 : 1) : MIN(rv_skip, 5);
    c_skip0 = c_skip; c_skip_slow = rv_skip == RV_SKIP_ADAPT ? 4 : 0; ad_n = 0;
    x_sbb = c_4k ? 12 * 1024 * 1024 : RT_XSB_BYTES;
    x_sbmax = RT_XSB_MAX;             /* 4K: 6 x 12 MB (test 19: 4 x 12 MB filled in 1.4 s at 12.5 fps) */
    rt_printf("raw frame %s, black borders %d columns / %d rows; keep 1 frame event of %d (%s)\n", c_4k ? "4K 3728x2052" : "FHD 2128x1208",
              c_obl, c_obt, c_skip, rv_skip <= 0 ? "Auto" : c_skip_slow ? "adaptive: 1 of 4 while the buffer is nearly full" : "set");
    m1_frame14 = m1_w * 14 / 8 * m1_h;  /* Canon's buffer holds at least this */
    if (c_mlv && !(c_crx && c_bpp == 14) && rt_pack_apply(c_bpp, c_crx ? 0 : 1))   /* lossless 14-bit: Canon's own format, no write */
    {
        snprintf(rt_last, sizeof(rt_last), "pack cfg unexpected");
        goto done;
    }
    pitch = m1_w * c_bpp / 8;
    ubuf = (uint32_t)UNCACHEABLE(a);    /* 0x64234A30 is already the uncached alias: unchanged */
    rt_printf("M1 w=%d h=%d addr=%08x (read at %08x) pitch=%d (%d-bit), 14-bit frame %d bytes\n", m1_w, m1_h, a, ubuf, pitch, c_bpp, m1_frame14);
    if (pitch * m1_h > m1_frame14 || (ubuf & 15)) { rt_printf("frame layout unexpected, abort\n"); snprintf(rt_last, sizeof(rt_last), "frame layout"); goto done; }

    /* crop: x on 64 px (16-byte aligned source rows at 10/12/14-bit), y even (Bayer), centred on the active area */
    {
        uint32_t ax = c_obl, ay = c_obt, aw = m1_w - c_obl, ah = m1_h - c_obt;
        if (full)
        {   /* whole lines (the active area starts at x 40, no 64-px step keeps it), rows from the first active one */
            crop_w = m1_w; crop_h = ah & ~1;
            c_x0 = 0; c_y0 = ay;
        }
        else
        {
            crop_w = MIN(crop_w, aw) & ~63; crop_h = MIN(crop_h, ah) & ~1;
            c_x0 = (ax + (aw - crop_w) / 2 + 32) & ~63;
            if (c_x0 + crop_w > m1_w) c_x0 = (m1_w - crop_w) & ~63;
            c_y0 = (ay + (ah - crop_h) / 2) & ~1;
        }
    }
    c_flat = crop_w == m1_w && c_x0 == 0;
setup_geom:
    c_rb = crop_w * c_bpp / 8;
    c_ch = crop_h; c_cw = crop_w;
    c_src = ubuf + c_y0 * pitch + c_x0 * c_bpp / 8;
    rt_active_area();
    r_top = c_y0; r_bot = c_y0 + crop_h - 1;
    /* keep the bottom probe >= 107 rows above the frame end (fork v16.6: the IRQ comes ~1 ms after that row) */
    {
        uint32_t pm = MAX(107, m1_h * 107 / 1290);
        if (m1_h > pm && r_bot > m1_h - pm) r_bot = MAX(r_top, m1_h - pm);
    }
    frame_bytes = c_rb * crop_h;
    slot_pre = c_mlv ? RT_VIDF_PRE : 0;
    slot_bytes = (frame_bytes + slot_pre + 4095) & ~4095;
    slot_null = c_mlv ? slot_bytes - slot_pre - frame_bytes : 0;   /* 0 or >= 16 (frame_bytes is a multiple of 16) */
    rt_printf("crop %dx%d at (%d,%d), %d bytes/row, %d bytes/frame, slot %d, %s copy; probe rows top %d bottom %d; "
              "active area x %d..%d y %d..%d\n", crop_w, crop_h, c_x0, c_y0, c_rb, frame_bytes, slot_bytes, c_flat ? "flat" : "strided",
              r_top, r_bot, c_ax1, c_ax2, c_ay1, c_ay2);
    if (c_mlv) rt_printf("MLV: VIDF %d + frameSpace %d before each frame, NULL block %d after\n", (int)sizeof(struct rt_vidf),
                         RT_VIDF_PRE - (int)sizeof(struct rt_vidf), slot_null);
    if (nch) goto after_alloc;          /* copy fallback: geometry redone, chunks kept */

    /* frame-end IRQ hook + survey */
    rt_hook();
    rt_survey();
    rt_flush();
    int irq_ok = hook_on && sv_irq_n >= 10 && sv_irq_new >= (sv_irq_n - 1) * 9 / 10 &&
                 (!sv_est || (sv_irq_med > sv_est * 95 / 100 && sv_irq_med < sv_est * 105 / 100)) &&
                 (!sv_irq_chk || sv_irq_settled >= sv_irq_chk * 9 / 10);
    if (irq_ok && !sv_irq_chk) rt_printf("sync: IRQ position not verified (no HPTimer samples)\n");
    int timer_ok = hpt_ok && sv_est >= 12000 && sv_est <= 200000;
    mode = c_video ? SYNC_AUTO : rt_sync_sel;
    if (mode == SYNC_AUTO) mode = irq_ok ? SYNC_IRQ : timer_ok ? SYNC_TIMER : -1;
    else if ((mode == SYNC_IRQ && !irq_ok) || (mode == SYNC_TIMER && !timer_ok)) mode = -1;
    rt_printf("sync: IRQ %s, timer %s -> using %s\n", irq_ok ? "usable" : "NOT usable", timer_ok ? "usable" : "NOT usable",
              mode < 0 ? "nothing (abort)" : rt_sync_name[mode]);
    if (mode < 0) { snprintf(rt_last, sizeof(rt_last), "RT%02d: no frame sync", rt_run_id); goto done; }
    if (mode == SYNC_TIMER) rt_unhook();
    if (c_video)
    {   /* stage 3: frame rate from the measured period. Lossless 10-bit: 23.98/24/25/29.97/30 only (card ~30-34 MiB/s);
         * 50/59.94: started, with a warning (needs ~47-55 MiB/s: stops at the first drop with Buffer full = Stop) */
        uint32_t per = mode == SYNC_IRQ ? sv_irq_med : sv_est, fn = 0, fd = 1000;
        rt_fps_of(per, &fn, &fd);
        uint32_t f100 = fd ? fn * 100 / fd : 0;
        int std = (fd == 1001 && (fn == 24000 || fn == 30000)) || (fd == 1000 && (fn == 24000 || fn == 25000 || fn == 30000));
        int hi = (fd == 1000 && fn == 50000) || (fd == 1001 && fn == 60000);
        rt_printf("frame rate: period %d us -> %d/%d fps: %s\n", per, fn, fd, std ? "ok" : hi ? "50/59.94, over this card" : "not supported");
        if (c_crx && c_bpp == 10 && !std && !hi)
        {
            snprintf(rt_last, sizeof(rt_last), "%d.%02d fps: use 23.98/25/29.97", f100 / 100, f100 % 100);
            goto done;
        }
        if (hi) NotifyBox(3000, "RAW %d.%02dp needs ~50 MB/s, card ~32: the clip will stop", f100 / 100, f100 % 100);
        if (rv_stop_req) { snprintf(rt_last, sizeof(rt_last), "cancelled"); goto done; }
    }

    if (c_crx)
    {   /* stage 2: a small raw ring (2 slots per chunk: short compressor latency), staging buffers, and shoot memory left
         * free for Canon's encoder (held aside while allocating) */
        int nres = rt_x_reserve();
        rt_alloc_chunks(c_4k ? 38 * 1024 * 1024 : RT_XRAW_CAP, 2);
        rt_alloc_staging();
        rt_x_unreserve();
        int left = rt_x_probe();
        rt_printf("lossless memory: %d x 8 MB held aside while allocating; raw ring %d MB, %d staging buffers (%d MB); "
                  "shoot memory left after: %d x 4 MB\n", nres, mem_total >> 20, nsb, x_mem >> 20, left);
    }
    else rt_alloc_chunks(RT_MEM_CAP, 64);
    rt_printf("memory: %d chunks, %d frame slots, %d MB of shoot memory in %d ms (%d failed requests)\n", nch, rt_total_slots(),
              mem_total >> 20, mem_alloc_ms, mem_fails);
    rt_flush();
    if (nch < 2) { snprintf(rt_last, sizeof(rt_last), "not enough memory (%d chunks)", nch); goto done; }
    if (c_crx && nsb < 2) { snprintf(rt_last, sizeof(rt_last), "not enough memory (staging %d)", nsb); goto done; }
after_alloc:
    if (rt_card_low())
    {
        rt_printf("card free %d MB: less than the buffer + 64 MB, not starting\n", (uint32_t)(c_free0 >> 20));
        snprintf(rt_last, sizeof(rt_last), "card full");
        goto done;
    }
    {
        uint32_t per = mode == SYNC_IRQ ? sv_irq_med : sv_est;
        uint32_t need = per ? (uint32_t)((uint64_t)frame_bytes * 1000000ULL / per / c_skip0 >> 20) : 0;   /* stage 4: 1 of N */
        rt_printf("buffer: %d frames = %d ms of video at the surveyed period %d us; data rate needed %d MiB/s\n", rt_total_slots(),
                  per ? (uint32_t)((uint64_t)rt_total_slots() * per / 1000) : 0, per, need);
    }

    if (!rt_begun) rt_begin();
    {
        int s = rt_copy_selftest();
        if (s == -2) { rt_fail(); snprintf(rt_last, sizeof(rt_last), "DMA timeout (self-test)"); goto done; }
        if (s && !c_flat)
        {   /* RP fallback: the strided copy (4/8-byte aligned lines) failed: record whole lines, flat copy */
            rt_printf("!! strided copy failed the self-test: recording whole %d-px lines (%dx%d) instead\n", m1_w, m1_w, crop_h);
            crop_w = m1_w; c_x0 = 0; c_flat = 1;
            goto setup_geom;
        }
        if (s) { snprintf(rt_last, sizeof(rt_last), "RT%02d: copy self-test failed", rt_run_id); goto done; }
    }
    rt_reslot();                        /* slots per chunk again: changes only after the fallback (bigger slots) */
    mem_total = 0;
    for (int i = 0; i < nch; i++) mem_total += ch[i].size;
    if (nch < 2) { snprintf(rt_last, sizeof(rt_last), "not enough memory (%d chunks)", nch); goto done; }
    {
        uint32_t us;
        if (rt_copy_rows(c_src, ch[0].base + slot_pre, c_ch, &us))
        { rt_printf("!! first EDMAC copy timed out\n"); rt_fail(); snprintf(rt_last, sizeof(rt_last), "DMA timeout"); goto done; }
        rt_printf("first frame copy: dma %d us\n", us);
    }
    if (c_crx)
    {   /* stage 2: encoder set up for the clip, then one warm-up encode of that first copy (the encoder init runs here,
         * and a refusal / hang shows before anything is recorded) */
        uint32_t sn[16];
        crx_rp_snapshot(sn);
        rt_printf("algsmgr: mgr %08x mode %x flags %x bufs %d/%d init %d/%d resources %d [%08x..%08x %x f%x]\n", sn[0], sn[1],
                  sn[2], sn[3], sn[4], sn[5], sn[6], sn[7], sn[8], sn[9], sn[10], sn[11]);
        if (crx_rp_begin()) { rt_printf("algsmgr manager pointer (0x5A34) is 0: no CRX encoder\n"); snprintf(rt_last, sizeof(rt_last), "CRX encoder not found"); goto done; }
        x_began = 1;
        crx_rp_depth(c_bpp);
        if (!rt_xsem) rt_xsem = create_named_semaphore("rr_crx", SEM_CREATE_LOCKED);
        if (!x_fl) x_fl = malloc(sizeof(*x_fl) * RT_MAXFR);
        x_stop = 0; x_frames = x_written = 0; x_bytes = x_enc_sum = x_cp_sum = 0; x_fln = 0; x_enc_rc = 0;
        x_enc_max = x_cp_max = x_free_max = x_wait_ms = x_max_used = 0; memset(x_hdr0, 0, sizeof(x_hdr0));
        crx_rp_hpc_retries = 0; crx_rp_free_lag = 0;
        uint32_t b0 = crx_rp_mgr_field(0x108), b1 = crx_rp_mgr_field(0x10C), us = 0, n = 0, pay = 0;
        int rc = 0;
        uint32_t *hd = crx_rp_encode(c_cw, c_ch, c_bpp, ch[0].base + slot_pre, c_cw, X_TEST_MS, &us, &rc);
        if (!hd)
        {
            rt_printf("!! warm-up encode: %s (%d): not recording. If it timed out, restart the camera before taking photos.\n",
                      rc ? "StartEncode refused" : "no callback in 3 s", rc);
            snprintf(rt_last, sizeof(rt_last), "CRX warm-up %s", rc ? "refused" : "TIMEOUT");
            if (!rc) x_done = 0;                /* the encode may still be in flight: keep the buffers, no FreeAll */
            goto done;
        }
        uint32_t need = rt_x_need(hd, &n, &pay);
        uint32_t fu = crx_rp_free(hd, b0, b1);
        uint32_t bp100 = (uint32_t)((uint64_t)pay * 800 / ((uint64_t)c_cw * c_ch));
        rt_printf("warm-up encode: %d us, %d entries, %d bytes (%d.%02d bits/px), record %d bytes; free %d us (bufs before %d/%d, now %d/%d); "
                  "HPCopy %d channels\n", us, n, pay, bp100 / 100, bp100 % 100, need, fu, b0, b1, crx_rp_mgr_field(0x108),
                  crx_rp_mgr_field(0x10C), crx_rp_hpc_channels());
        if (!need || need + 4096 + 16 > x_sbb || fu >= 500000)
        {
            rt_printf("!! warm-up result unusable (record %d bytes, free %d us): not recording\n", need, fu);
            snprintf(rt_last, sizeof(rt_last), "CRX warm-up failed");
            if (fu >= 500000) x_done = 0;       /* free not confirmed: keep the buffers, no FreeAll */
            goto done;
        }
    }

    if (c_video && rv_stop_req) { rt_printf("stopped during the set-up: no clip\n"); snprintf(rt_last, sizeof(rt_last), "cancelled"); goto done; }
    rt_part_name(w_name, rt_run_id, 0);
    w_file = FIO_CreateFile(w_name);
    if (!w_file) { rt_printf("cannot create %s\n", w_name); snprintf(rt_last, sizeof(rt_last), "cannot create %s", w_name); goto done; }
    w_part = 0; w_fsize = 0; w_bytes = 0; w_n = 0; w_us_sum = 0; w_us_min = 0xFFFFFFFF; w_us_max = 0; w_stop = 0; w_err = 0; w_done = 0; w_part_frames = 0;
    if (c_mlv && !mlv_hdr) mlv_hdr = malloc(RT_HDR_BYTES);
    if (c_mlv && !mlv_hdr) { rt_printf("no memory for the MLV header\n"); FIO_CloseFile(w_file); w_file = 0; w_done = 1; goto done; }
    if (c_mlv)
    {
        rt_fps_of(mode == SYNC_IRQ ? sv_irq_med : sv_est, &mlv_fps_nom, &mlv_fps_den);
        mlv_fps_den *= c_skip0;         /* stage 4: recorded rate = sensor rate / N (adaptive: the fast rate; VIDF timestamps are exact) */
        mlv_guid = ((uint64_t)rt_us() << 32) ^ (uint64_t)get_ms_clock() * 2654435761u ^ rt_run_id;
        if (c_video)
        {   /* stage 3: WBAL / EXPO / LENS as shot (lens_info; PROP_ISO is not read on this port: ISO may be 0) */
            rv_meta_fill();
            rt_printf("metadata: WB mode %d, %d K, gains %d/%d/%d, shift gm %d ba %d; ISO %d (iso %d, auto %d, raw %d, analog %d, "
                      "digital %d); shutter raw %d = %d us; lens '%s' id %x, %d mm, f/%d.%d, focus %d, IS %d, AF %d\n",
                      lens_info.wb_mode, lens_info.kelvin, lens_info.WBGain_R, lens_info.WBGain_G, lens_info.WBGain_B,
                      lens_info.wbs_gm, lens_info.wbs_ba, rv_expo.isoValue, lens_info.iso, lens_info.iso_auto, lens_info.raw_iso,
                      lens_info.iso_analog_raw, lens_info.iso_digital_ev, lens_info.raw_shutter, (uint32_t)rv_expo.shutterValue,
                      lens_info.name, lens_info.lens_id, lens_info.focal_len, lens_info.aperture / 10, lens_info.aperture % 10,
                      lens_info.focus_dist, lens_info.IS, af_mode);
        }
        rt_mlv_build_hdr(0, 0);
        if (FIO_WriteFile(w_file, mlv_hdr, RT_HDR_BYTES) != RT_HDR_BYTES)
        { rt_printf("cannot write MLV header\n"); FIO_CloseFile(w_file); w_file = 0; w_done = 1; goto done; }
        w_fsize = RT_HDR_BYTES;
        rt_printf("MLV: %d/%d fps, black %d white %d at %d-bit, guid %08x%08x\n", mlv_fps_nom, mlv_fps_den,
                  (RR_BLACK14 + (c_bpp < 14 ? 1 << (13 - c_bpp) : 0)) >> (14 - c_bpp), RR_WHITE14 >> (14 - c_bpp), c_bpp,
                  (uint32_t)(mlv_guid >> 32), (uint32_t)mlv_guid);
    }
    else rt_printf("BIN: frames of %d bytes in Canon's LSB-first 14-bit order, each padded to a %d-byte slot\n", frame_bytes, slot_bytes);
    if (c_crx) rt_printf("MLV lossless: each frame a VIDF with a CRXV record (fork layout), %d staging buffers of %d MB\n", nsb, x_sbb >> 20);
    rt_t0 = rt_us();
    c_evn = 0;
    task_create("rr_writer", RT_WR_PRIO, 0x1000, c_crx ? rt_writer_crx : rt_writer, 0);
    if (c_crx) { x_done = 0; task_create("rr_crx", RT_XPRIO, 0x1000, rt_crx_task, 0); }
    rt_flush();

    /* capture in a high-priority task that blocks between frames */
    nfr = frames = drops = dups = missed = late = tears = topchg = botchg = torn = ntl = irq_timeouts = 0;
    cur = -1; next_fill = 0; first_drop_ms = -1; c_abort = 0;
    first_t = next_tl = max_used = dmax = dsum = last_rec_bot = t_last_ev = 0;
    c_ts64 = 0; c_td_prev = 0;
    c_mode = mode; c_dur_s = dur_s; c_est = sv_est; c_done = 0;
    uint32_t irq0 = irq_n;
    rt_drain(rt_csem);
    if (!c_video) NotifyBox(dur_s * 1000 + 1000, "RAW rec test: recording %d s...", dur_s);
    else { rv_t0_ms = rv_wt_prev = get_ms_clock(); rv_wb_prev = 0; rv_rate10 = 0; rv_state = RV_REC; info_led_on(); }
    task_create("rr_capture", RT_CAP_PRIO, 0x1000, rt_capture_task, 0);
    if (!c_video)
    {
        take_semaphore(rt_csem, (dur_s + 10) * 1000);
        if (!c_done) { rt_printf("capture task did not finish in time\n"); for (int i = 0; i < 500 && !c_done; i++) msleep(10); }
    }
    else
    {   /* stage 3: until the capture task stops (trigger, card, error, drop); screen feedback every 250 ms */
        uint32_t t_req = 0;
        while (!c_done)
        {
            take_semaphore(rt_csem, 250);
            if (c_done) break;
            rv_draw();
            if (rv_stop_req && !t_req) t_req = get_ms_clock();
            if (t_req && get_ms_clock() - t_req > 15000) { rt_printf("capture task did not stop within 15 s of the request\n"); break; }
        }
        rv_state = RV_STOP;
        info_led_off();
        rv_draw();
    }
    uint32_t irq_rec = irq_n - irq0;
    uint32_t dur_ms = (uint32_t)(c_ts64 / 1000);    /* stage 3: from the 64-bit clip time */
    if (!c_done)
    {   /* never free what a live capture task may still use */
        rt_printf("!! capture task still running after 15 s: hook, DMA session, lock and buffers left as they are\n");
        rt_pack_restore();              /* Canon's 14-bit format back; harmless for a copy in flight */
        snprintf(rt_last, sizeof(rt_last), "capture task stuck");
        rt_flush();
        goto out_stuck;
    }

    /* hand over the partial chunk, stop the writer */
    if (cur >= 0) { if (ch[cur].n) { ch[cur].state = CH_FULL; give_semaphore(c_crx ? rt_xsem : rt_wsem); } else ch[cur].state = CH_FREE; }
    uint32_t ts = rt_us();
    if (c_crx)                          /* stage 2: compress what is left, then let the writer finish */
    {
        x_stop = 1;
        give_semaphore(rt_xsem);
        for (int i = 0; i < 3000 && !x_done; i++) msleep(10);
        if (!x_done) rt_printf("!! compressor still busy after 30 s: encoder, staging and chunks left as they are\n");
        rt_printf("compressor finished %d ms after the capture\n", (rt_us() - ts) / 1000);
    }
    w_stop = 1;
    give_semaphore(rt_wsem);
    for (int i = 0; i < 3000 && !w_done; i++) msleep(10);
    uint32_t drain_ms = (rt_us() - ts) / 1000;
    if (w_done)
    {
        if (c_mlv) rt_mlv_close(w_file, w_part, w_part_frames);
        else FIO_CloseFile(w_file);
        w_file = 0;
        if (!w_bytes && !w_part) { FIO_RemoveFile(w_name); rt_printf("no frames written: %s removed\n", w_name); }
    }
    else rt_printf("writer still busy after 30 s; file left open, buffers kept\n");
    if (!c_abort) rt_end();
    rt_unhook();

    /* summary */
    {
        uint64_t wus = w_us_sum, wb = w_bytes;
        uint32_t wmax = w_us_max, wmin = w_n ? w_us_min : 0;
        uint32_t est = mode == SYNC_IRQ ? sv_irq_med : c_est;
        uint32_t fn, fd;
        rt_fps_of(mode == SYNC_IRQ ? sv_irq_med : sv_est, &fn, &fd);
        if (fd != 1000 || fn % 1000 == 0) est = (uint32_t)(1000000ULL * fd / fn);
        uint32_t need10 = est ? (uint32_t)((uint64_t)frame_bytes * 10000000ULL / est / c_skip0 / (1024 * 1024)) : 0;   /* stage 4: 1 of N */
        uint32_t card10 = wus ? (uint32_t)(wb * 10000000ULL / wus / (1024 * 1024)) : 0;
        uint32_t wall10 = dur_ms ? (uint32_t)(wb * 10000000ULL / ((uint64_t)dur_ms * 1000 + drain_ms * 1000) / (1024 * 1024)) : 0;
        uint16_t hist[256];
        memset(hist, 0, sizeof(hist));
        int nl = 0;
        for (int i = 0; i < MIN(nfr, RT_MAXFR); i++) if (!(fl[i].flags & (F_DROP | F_DUP))) { hist[fl[i].lat]++; nl++; }
        uint32_t l50 = 0, l90 = 0, lmax = 0;
        for (int v = 0, c = 0; v < 256; v++)
        {
            if (!hist[v]) continue;
            if (c <= nl / 2 && c + hist[v] > nl / 2) l50 = v;
            if (c <= nl * 9 / 10 && c + hist[v] > nl * 9 / 10) l90 = v;
            c += hist[v]; lmax = v;
        }
        rt_printf("RESULT run %d: sync %s, %dx%d %d-bit, %d.%03d s, %d frame events, %d recorded, %d dropped (buffer full; first at %d ms), "
                  "%d missed, %d duplicates skipped, %d torn, %d written to card%s%s\n", rt_run_id, rt_sync_name[mode], c_cw, c_ch, c_bpp,
                  dur_ms / 1000, dur_ms % 1000, nfr, frames, drops, first_drop_ms, missed, dups, torn,
                  c_crx ? (uint32_t)x_written : (uint32_t)(wb / slot_bytes), c_stop_why[0] ? "; stopped: " : "", c_stop_why);
        rt_printf("RESULT frame period %d us (survey %d, IRQ %d), %d/%d fps; data rate needed %d.%d MiB/s; card %d.%d MiB/s while writing, "
                  "%d.%d MiB/s overall; %d writes, min %d max %d us; buffer peak %d of %d frames; drain %d ms\n",
                  est, sv_est, sv_irq_med, fn, fd, need10 / 10, need10 % 10, card10 / 10, card10 % 10, wall10 / 10, wall10 % 10,
                  w_n, wmin, wmax, max_used, rt_total_slots(), drain_ms);
        rt_printf("RESULT copy dma avg %d max %d us; start latency p50 %d.%d p90 %d.%d max %d.%d ms; late %d, tear %d, "
                  "topchg %d, botchg %d; IRQs during capture %d, IRQ timeouts %d; writer err %d\n",
                  frames ? dsum / frames : 0, dmax, l50 / 10, l50 % 10, l90 / 10, l90 % 10, lmax / 10, lmax % 10,
                  late, tears, topchg, botchg, irq_rec, irq_timeouts, w_err);
        rt_printf("RESULT memory: %d chunks, %d MB, %d frame slots (%d bytes each); files %s (last part %d), %d MB, format %s\n",
                  nch, mem_total >> 20, rt_total_slots(), slot_bytes, w_name, w_part, (uint32_t)(wb >> 20), fmt_name);
        snprintf(rt_last, sizeof(rt_last), "RT%02d %s %d-bit: %d rec, %d drop, %d miss, %d torn", rt_run_id, rt_sync_name[mode], c_bpp,
                 frames, drops, missed, torn);
        if (c_skip_slow)                /* stage 4.1 */
        {
            rt_printf("RESULT adaptive rate: %d switch(es), now 1 of %d:", ad_n, c_skip);
            for (int i = 0; i < MIN(ad_n, RT_ADMAX); i++) rt_printf(" %d ms->1/%d", ad_ms[i] >> 4, ad_ms[i] & 15);
            rt_printf("%c", 10);        /* end of line */
        }
        if (c_crx)                      /* stage 2 */
        {
            uint32_t nx = x_frames ? x_frames : 1;
            uint64_t px = (uint64_t)c_cw * c_ch * nx;
            uint32_t bp100 = (uint32_t)(x_bytes * 800 / px), pct = (uint32_t)(x_bytes * 100 / ((uint64_t)frame_bytes * nx));
            uint32_t xneed10 = est ? (uint32_t)(x_bytes / nx * 10000000ULL / est / c_skip0 / (1024 * 1024)) : 0;   /* stage 4: 1 of N */
            rt_printf("RESULT lossless: %d frames compressed, %d written; %d.%02d bits/px (%d pct of raw %d-bit), avg %d bytes/frame, "
                      "needs %d.%d MiB/s at this frame rate; encode avg %d max %d us; HPCopy avg %d max %d us (%d retries); "
                      "free max %d us (lag %d); compressor waited %d ms for staging; raw ring peak %d of %d frames; encoder rc %d\n",
                      x_frames, x_written, bp100 / 100, bp100 % 100, pct, c_bpp, (uint32_t)(x_bytes / nx), xneed10 / 10, xneed10 % 10,
                      (uint32_t)(x_enc_sum / nx), x_enc_max, (uint32_t)(x_cp_sum / nx), x_cp_max, crx_rp_hpc_retries, x_free_max,
                      crx_rp_free_lag, x_wait_ms, x_max_used, rt_total_slots(), x_enc_rc);
            rt_printf("RESULT lossless: first CMP1 bytes %08x %08x %08x %08x; staging %d x %d MB; per-frame list ML/LOGS/RREC%02d.CXF\n",
                      x_hdr0[0], x_hdr0[1], x_hdr0[2], x_hdr0[3], nsb, x_sbb >> 20, rt_run_id);
            snprintf(rt_last, sizeof(rt_last), "RT%02d LL%d: %d rec, %d drop, %d.%02d bpp%s", rt_run_id, c_bpp, (int)x_written, drops,
                     bp100 / 100, bp100 % 100, w_err ? " ERR" : "");
        }
        if (c_video)
        {   /* stage 3: clip summary for the NotifyBox / menu */
            int nw = c_crx ? (int)x_written : (int)(wb / slot_bytes);
            int user = !strcmp(c_stop_why, "by user");
            rt_printf("RESULT clip ML/%s.MLV: %d frames written in %d part(s), %d dropped, %d missed, %d.%03d s; stopped %s\n", rv_clip,
                      nw, w_part + 1, drops, missed, dur_ms / 1000, dur_ms % 1000, c_stop_why[0] ? c_stop_why : "?");
            snprintf(rt_last, sizeof(rt_last), "%s: %d fr, %d drop, %d s%s%s", rv_clip, nw, drops, dur_ms / 1000,
                     user || !c_stop_why[0] ? "" : ", ", user ? "" : c_stop_why);
            rv_clips++;
        }
    }
    rt_flush();
    for (int i = 0; i < ntl; i++)
    {
        rt_printf("TL %7d ms frames %6d drops %5d buffered %3d staging %d written %6d MB\n", tl[i].t_ms, tl[i].frames,
                  tl[i].drops, tl[i].used, tl[i].sb, tl[i].mb_written);
        if (rt_loglen > RT_LOGLEN - 512) rt_flush();
    }
    rt_flush();
    for (int i = 0; i < MIN(w_n, RT_MAXW) && !c_video; i++)
        rt_printf("W %6d ms %7d us %9d bytes\n", wl[i].t_ms, wl[i].us, wl[i].bytes);
    rt_flush();
    if (!c_video)                       /* stage 3: no per-frame files per clip (rings, summary only) */
    {
        char n[40]; snprintf(n, sizeof(n), "ML/LOGS/RREC%02d.IDX", rt_run_id);
        FILE *f = FIO_CreateFile(n);
        if (f) { FIO_WriteFile(f, fl, sizeof(*fl) * MIN(nfr, RT_MAXFR)); FIO_CloseFile(f); }
        rt_printf("per-frame list %s: %d records of 8 bytes {t_us u32, dma_us u16, lat 0.1ms u8, flags u8}\n", n, MIN(nfr, RT_MAXFR));
    }
    if (c_crx && x_fl && x_fln && !c_video)   /* stage 2: per compressed frame, text (tab-separated) */
    {
        rt_flush();
        char keep[32];
        memcpy(keep, rt_logname, sizeof(keep));
        snprintf(rt_logname, sizeof(rt_logname), "ML/LOGS/RREC%02d.CXF", rt_run_id);
        rt_printf("frame\tbytes\tbits_per_px_x100\tencode_us\thpcopy_us\tfree_us\tstaging_wait_ms\n");
        for (uint32_t i = 0; i < MIN(x_fln, RT_MAXFR); i++)
        {
            struct x_fr *e = &x_fl[i];
            rt_printf("%d\t%d\t%d\t%d\t%d\t%d\t%d\n", e->fn, e->bytes, (uint32_t)((uint64_t)e->bytes * 800 / ((uint64_t)c_cw * c_ch)),
                      e->enc, e->cp, e->fr, e->wait);
            if (rt_loglen > RT_LOGLEN - 512) rt_flush();
        }
        rt_flush();
        memcpy(rt_logname, keep, sizeof(keep));
    }
done:
    rt_unhook();
    rt_pack_restore();
    if (lv_raw) { call("lv_save_raw", 0); rt_printf("raw tap switched off again\n"); }
    if (rt_begun) rt_end();
    rt_x_unreserve();                   /* stage 2: only after an early exit */
    if (x_began && x_done)              /* stage 2: encoder back to Canon (never while an encode may be in flight) */
    {
        int r = crx_rp_end();
        uint32_t sn[16];
        crx_rp_snapshot(sn);
        rt_printf("encoder handed back: FreeAllEncBuffer %d; mgr bufs %d/%d init %d resources %d\n", r, sn[3], sn[4], sn[5], sn[7]);
    }
    else if (x_began) rt_printf("!! encoder state unknown (no FreeAll): restart the camera before taking photos\n");
    if (w_done && x_done) { rt_free_chunks(); if (!crx_rp_hpc_lost) rt_free_staging(); else rt_printf("!! HPCopy without completion: staging buffers kept\n"); }
    rt_unlock();
    rt_printf("keep-awake: %d timer resets (PROP_ICU_AUTO_POWEROFF = 3, every 5 s)\n", rt_awake_calls);
    rt_printf("done t=%d ms (run took %d ms)\n", get_ms_clock(), get_ms_clock() - t_start);
    rt_flush();
out_stuck:
    rt_runs++;
out:
    rt_awake_on = 0;                    /* the keep-awake task ends within 100 ms */
    if (c_video) { rv_clear(); NotifyBox(8000, "RAW video: %s", rt_last[0] ? rt_last : "done"); }
    else NotifyBox(8000, "RAW rec test: %s", rt_last[0] ? rt_last : "done");
    if (c_done && w_done)               /* a stuck capture / writer task keeps its buffers (and the log) */
    {
        if (rt_logbuf) free(rt_logbuf);
        if (fl) free(fl);
        if (wl) free(wl);
        if (tl) free(tl);
        rt_logbuf = 0; fl = 0; wl = 0; tl = 0;
    }
    if (smp) free(smp);                 /* survey only: the HPTimer sampler is done with it */
    smp = 0;
    info_led_blink(3, 100, 100);
    rv_state = RV_IDLE; rv_stop_req = 0;
    c_video = 0;
    rt_busy = 0;
}

/* ---- stage 2: CRX encode test (fork crxtest_r.c "CRX encode test" + the v4.21 copy source) ----
 * One FHD raw frame is M2M-copied right after a frame-end IRQ (as the recorder does) into a shoot_malloc buffer, then
 * encoded by Canon's CRX encoder at 14-bit and again at the Format's depth (10/12-bit: pack unit in Canon's LSB-first
 * order, the order the encoder reads). Each result is HPCopied into a staging buffer exactly as the recorder stages it
 * and saved as a one-frame lossless MLV (ML/CXnnA.MLV = 14-bit, ML/CXnnB.MLV = 10/12-bit) holding the CRXV VIDF and the
 * encoded source frame as a 'RAWV' block (Canon order, the fork's verify-frame block), so the PC can decode and compare.
 * Log: ML/LOGS/CRXTnn.TXT (flushed after every step: survives a hang). Every wait has a timeout; on a failure the
 * encoder is handed back (FreeAllEncBuffer) unless an encode may still be in flight, and LiveView is left running. */
static void cx_hexline(const char *tag, uint32_t a, int n)
{
    char b[160]; int k = 0;
    for (int i = 0; i < n && k < (int)sizeof(b) - 4; i++) k += snprintf(b + k, sizeof(b) - k, "%02x", *(volatile uint8_t *)(a + i));
    b[k] = 0;
    rt_printf("%s %s\n", tag, b);
}

static void cx_mgr_log(const char *when)
{
    uint32_t sn[16];
    crx_rp_snapshot(sn);
    if (!sn[0]) { rt_printf("%s: algsmgr manager pointer (0x5A34) is 0\n", when); return; }
    rt_printf("%s: mgr %08x mode %x flags %x bufs %d/%d init id0 %d id1 %d; resources %d: [%08x..%08x size %x flags %x] "
              "[%08x..%08x size %x flags %x]\n", when, sn[0], sn[1], sn[2], sn[3], sn[4], sn[5], sn[6], sn[7], sn[8], sn[9],
              sn[10], sn[11], sn[12], sn[13], sn[14], sn[15]);
}

static uint32_t be32(uint32_t a)
{
    volatile uint8_t *p = (volatile uint8_t *)a;
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}

static char cx_last[64] = "";
static int cx_runs;

static void cx_test_task(void *unused)
{
    int lv_raw = 0, began = 0, inflight = 0, saved = 0, tried = 0;
    uint32_t t_start = get_ms_clock();
    struct memSuite *s_src = 0, *s_stg = 0;
    uint32_t src = 0, stg = 0;
    rt_logbuf = malloc(RT_LOGLEN);
    if (!irq_log) irq_log = malloc(sizeof(*irq_log) * RT_MAXIRQ);
    if (!mlv_hdr) mlv_hdr = malloc(RT_HDR_BYTES);
    rt_loglen = 0; rt_logname[0] = 0;
    hook_on = 0; pk_applied = 0; c_crx = 1; c_mlv = 1;
    snprintf(cx_last, sizeof(cx_last), "failed");
    if (!rt_logbuf || !irq_log || !mlv_hdr) { snprintf(cx_last, sizeof(cx_last), "out of memory (ML heap)"); goto out; }
    if (!rt_dsem) rt_dsem = create_named_semaphore("rr_dma", SEM_CREATE_LOCKED);
    if (!rt_fsem) rt_fsem = create_named_semaphore("rr_frm", SEM_CREATE_LOCKED);

    int lvw = rt_wait_lv(8000);
    FIO_CreateDirectory("ML/LOGS");
    int id = 0;
    for (; id < 99; id++)
    {
        char n[40], m[32];
        snprintf(n, sizeof(n), "ML/LOGS/CRXT%02d.TXT", id); snprintf(m, sizeof(m), "ML/CX%02dA.MLV", id);
        if (!is_file(n) && !is_file(m)) break;
    }
    rt_run_id = id;
    snprintf(rt_logname, sizeof(rt_logname), "ML/LOGS/CRXT%02d.TXT", id);
    if (rt_crop_sel < 0 || rt_crop_sel >= COUNT(rt_crop_wh)) rt_crop_sel = CROP_1080;
    if (rt_fmt_sel < 0 || rt_fmt_sel > FMT_BIN14) rt_fmt_sel = FMT_BIN14;
    int full = rt_crop_sel == CROP_FULL, want = rt_fmt_bpp[rt_fmt_sel];
    {
        struct tm now;
        memset(&now, 0, sizeof(now));
        LoadCalendarFromRTC(&now);
        rt_printf("=== CRX encode test (RP) " RR_VER ", build %s, test %d, %04d-%02d-%02d %02d:%02d:%02d\n", build_version, id,
                  now.tm_year + 1900, now.tm_mon + 1, now.tm_mday, now.tm_hour, now.tm_min, now.tm_sec);
    }
    rt_printf("settings: crop %s, depths 14%s; LV wait %s, lv=%d lv_movie_select=%d; HPCopy channels %d\n",
              full ? "full frame" : rt_crop_sel == CROP_1080 ? "1920x1080" : "1920x800", want == 14 ? "" : want == 12 ? " + 12" : " + 10",
              lvw ? "TIMED OUT" : "ok", lv ? 1 : 0, lv_movie_select, crx_rp_hpc_channels());
    rt_flush();
    if (lv_movie_select != LVMS_ENABLE_MOVIE) { rt_printf("not in movie mode: no test\n"); snprintf(cx_last, sizeof(cx_last), "needs movie mode"); goto done; }
    cx_mgr_log("start");
    if (!crx_rp_mgr()) { snprintf(cx_last, sizeof(cx_last), "CRX encoder not found"); goto done; }

    int st = rt_lock();
    rt_printf("resource lock {0x100AD, 0x100BB}: %d\n", st);
    if (st) { snprintf(cx_last, sizeof(cx_last), "copy engine busy (%d)", st); goto done; }
    if (!MEM(RT_PATH + 0x40)) { call("lv_save_raw", 1); lv_raw = 1; }
    {
        uint32_t t0 = get_ms_clock();
        while (get_ms_clock() - t0 < 3000 && !(MEM(RT_PATH + 0x40) && MEM(RT_PATH + 0x10) && MEM(RT_PATH + 0x58))) msleep(50);
        msleep(500);
    }
    m1_w = MEM(RT_PATH + 0x10); m1_h = MEM(RT_PATH + 0x14);
    uint32_t a = MEM(RT_PATH + 0x58);
    rt_printf("M1 path: tap %d (%s), mode %d, w/h %dx%d, buffer %08x, pack cfg {%d,%d,%d,%d,%d}\n", MEM(RT_PATH + 0x40),
              lv_raw ? "turned on" : "was on", MEM(RT_PATH), m1_w, m1_h, a, MEM(RT_PATH + 0x64), MEM(RT_PATH + 0x68),
              MEM(RT_PATH + 0x6C), MEM(RT_PATH + 0x70), MEM(RT_PATH + 0x74));
    if (m1_w != RR_FHD_W || m1_h != RR_FHD_H || !a || MEM(RT_PATH + 0x6C) != 2)
    { snprintf(cx_last, sizeof(cx_last), "needs FHD (raw %dx%d)", m1_w, m1_h); rt_printf("%s\n", cx_last); goto done; }
    ubuf = (uint32_t)UNCACHEABLE(a);
    m1_frame14 = m1_w * 14 / 8 * m1_h;

    /* crop: as the recorder (x on 64 px, y even, centred on the active area; full = whole lines from row 28) */
    uint32_t crop_w = rt_crop_wh[rt_crop_sel][0], crop_h = rt_crop_wh[rt_crop_sel][1];
    {
        uint32_t ax = RR_OB_LEFT, ay = RR_OB_TOP, aw = m1_w - RR_OB_LEFT, ah = m1_h - RR_OB_TOP;
        if (full) { crop_w = m1_w; crop_h = ah & ~1; c_x0 = 0; c_y0 = ay; }
        else
        {
            crop_w = MIN(crop_w, aw) & ~63; crop_h = MIN(crop_h, ah) & ~1;
            c_x0 = (ax + (aw - crop_w) / 2 + 32) & ~63;
            if (c_x0 + crop_w > m1_w) c_x0 = (m1_w - crop_w) & ~63;
            c_y0 = (ay + (ah - crop_h) / 2) & ~1;
        }
    }
    c_flat = crop_w == m1_w && c_x0 == 0;
    c_cw = crop_w; c_ch = crop_h;
    r_top = c_y0; r_bot = MIN(c_y0 + crop_h - 1, m1_h - MAX(107, m1_h * 107 / 1290));
    rt_active_area();

    int m0 = rt_x_probe();
    uint32_t src_sz = crop_w * 14 / 8 * crop_h + 4096;
    s_src = shoot_malloc_suite_contig(src_sz);
    s_stg = shoot_malloc_suite_contig(RT_XSB_BYTES + 4096);
    if (s_src) src = ((uint32_t)UNCACHEABLE(GetMemoryAddressOfMemoryChunk(GetFirstChunkFromSuite(s_src))) + 4095) & ~4095u;
    if (s_stg) stg = ((uint32_t)UNCACHEABLE(GetMemoryAddressOfMemoryChunk(GetFirstChunkFromSuite(s_stg))) + 4095) & ~4095u;
    if (s_src && (uint32_t)GetSizeOfMemoryChunk(GetFirstChunkFromSuite(s_src)) < src_sz) src = 0;
    if (s_stg && (uint32_t)GetSizeOfMemoryChunk(GetFirstChunkFromSuite(s_stg)) < RT_XSB_BYTES + 4096) stg = 0;
    int m1 = rt_x_probe();
    rt_printf("buffers: source %08x (%d bytes), staging %08x (%d MB); shoot memory free before %d, after %d x 4 MB\n", src, src_sz,
              stg, RT_XSB_BYTES >> 20, m0, m1);
    rt_flush();
    if (!src || !stg) { snprintf(cx_last, sizeof(cx_last), "no shoot memory"); goto done; }
    sync_caches();

    pitch = m1_w * 14 / 8;
    if (!rt_begun) rt_begin();
    rt_hook();
    if (crx_rp_begin()) { snprintf(cx_last, sizeof(cx_last), "CRX encoder not found"); goto done; }
    began = 1;
    rt_printf("crx_rp_begin: id 0 init flag cleared\n");
    rt_flush();

    int depths[2] = { 14, want }, nd = want == 14 ? 1 : 2, nok = 0;
    char res[2][24] = { "", "" };
    for (int d = 0; d < nd; d++)
    {
        int bpp = depths[d];
        tried++;
        rt_printf("---- pass %d: %d-bit\n", d + 1, bpp);
        if (bpp != 14 && rt_pack_apply(bpp, 0)) { rt_printf("pack unit %d-bit not applied: pass skipped\n", bpp); snprintf(res[d], sizeof(res[d]), "%d: pack", bpp); continue; }
        c_bpp = bpp;
        pitch = m1_w * bpp / 8;
        c_rb = crop_w * bpp / 8;
        c_src = ubuf + c_y0 * pitch + c_x0 * bpp / 8;
        frame_bytes = c_rb * crop_h;
        /* one frame right after its frame-end IRQ (the copy is the encoder's source: tearing would not matter for
         * the lossless check, the IRQ only gives a clean picture) */
        int irq = 0;
        if (hook_on)
        {
            rt_drain(rt_fsem);
            irq_armed = 1;
            irq = !take_semaphore(rt_fsem, 500);
            irq_armed = 0;
        }
        uint32_t top0 = rt_probe(r_top), cus = 0, t0 = rt_us();
        if (rt_copy_rows(c_src, src, crop_h, &cus))
        { rt_printf("!! EDMAC copy timed out\n"); rt_fail(); snprintf(cx_last, sizeof(cx_last), "DMA timeout"); goto done; }
        rt_printf("copy: %dx%d %d-bit, %d bytes/row (%s), %d bytes, dma %d us (%d us total), %s, top row %s during the copy\n",
                  crop_w, crop_h, bpp, c_rb, c_flat ? "flat" : "strided", frame_bytes, cus, rt_us() - t0,
                  irq ? "right after a frame-end IRQ" : hook_on ? "NO IRQ in 500 ms" : "no IRQ hook", rt_probe(r_top) == top0 ? "unchanged" : "CHANGED");
        int was = crx_rp_depth(bpp);
        uint32_t b0 = crx_rp_mgr_field(0x108), b1 = crx_rp_mgr_field(0x10C), us = 0;
        rt_printf("encoder: id 0 init flag was %d%s; bufs before %d/%d; StartEncode type 0, %dx%d %d-bit, line %d px, source %08x\n",
                  was, d ? " (cleared for the new depth)" : "", b0, b1, crop_w, crop_h, bpp, crop_w, src);
        rt_flush();
        int rc = 0;
        uint32_t te = rt_us();
        uint32_t *hd = crx_rp_encode(crop_w, crop_h, bpp, src, crop_w, X_TEST_MS, &us, &rc);
        uint32_t wall = rt_us() - te;
        if (!hd)
        {
            if (rc) rt_printf("!! StartEncode refused: %d\n", rc);
            else { rt_printf("!! TIMEOUT: no encode callback after %d ms. Restart the camera before taking photos.\n", wall / 1000); inflight = 1; }
            snprintf(res[d], sizeof(res[d]), "%d: %s", bpp, rc ? "refused" : "TIMEOUT");
            cx_mgr_log("after the failed encode");
            goto done;
        }
        rt_printf("encoded: callback after %d us (%d us since the call), handle %08x: %08x %08x %08x %08x %08x %08x %08x %08x %08x\n",
                  us, wall, hd, hd[0], hd[1], hd[2], hd[3], hd[4], hd[5], hd[6], hd[7], hd[8]);
        cx_mgr_log("encoded");
        uint32_t ha = 0, hs = 0, n = 0, *ea = 0, *es = 0, pay = 0;
        int pr = crx_rp_parts(hd, &ha, &hs, &n, &ea, &es);
        rt_printf("GetMainHeader/GetRingList: %d; header %08x size %d; %d entries\n", pr, ha, hs, n);
        if (pr == 0 || pr == -4)
            for (uint32_t i = 0; i < n && i < 40; i++) { rt_printf("  entry %d: %08x size %d\n", i, ea[i], es[i]); pay += es[i]; }
        if (d == 0) rt_printf("shoot memory free while the result is held: %d x 4 MB\n", rt_x_probe());
        rt_flush();
        int r = -11; uint32_t cp = 0;
        if (!pr)
        {
            struct rt_vidf v;
            memset(&v, 0, sizeof(v));
            v.frame = 0; v.ts = 0; v.crop_x = c_x0 & ~7; v.crop_y = c_y0; v.pan_x = c_x0; v.pan_y = c_y0;
            r = rt_x_stage(hd, us, &v, stg, RT_XSB_BYTES - 8192, &cp);
            rt_printf("staged (HPCopy): %d (record bytes or error), %d us, %d retries, %d lost\n", r, cp, crx_rp_hpc_retries, crx_rp_hpc_lost);
        }
        uint32_t fu = crx_rp_free(hd, b0, b1);
        rt_printf("FreeEncBuffer: %d us%s; bufs now %d/%d (lag count %d)\n", fu, fu >= 500000 ? " (NO callback: state unknown)" : "",
                  crx_rp_mgr_field(0x108), crx_rp_mgr_field(0x10C), crx_rp_free_lag);
        if (fu >= 500000) { inflight = 1; snprintf(res[d], sizeof(res[d]), "%d: free?", bpp); goto done; }
        if (d == 0) rt_printf("shoot memory free after the free: %d x 4 MB\n", rt_x_probe());
        if (r <= 0) { snprintf(res[d], sizeof(res[d]), "%d: err %d", bpp, r); rt_flush(); if (bpp != 14) rt_pack_restore(); continue; }
        uint32_t c1 = stg + 64 + 192;
        cx_hexline("CMP1 header (staged copy):", c1, MIN(hs, 48));
        rt_printf("CMP1 fields (big-endian): width %d height %d tile %dx%d bits %d planes %d enc %d levels %d\n", be32(c1 + 8),
                  be32(c1 + 12), be32(c1 + 16), be32(c1 + 20), *(volatile uint8_t *)(c1 + 24), *(volatile uint8_t *)(c1 + 25) >> 4,
                  *(volatile uint8_t *)(c1 + 26) >> 4, *(volatile uint8_t *)(c1 + 26) & 15);
        uint32_t e1 = c1 + AL64(hs);
        cx_hexline("entry 0 (staged copy), first 32 bytes:", e1, 32);
        int hb = *(volatile uint8_t *)(c1 + 24);
        if (hb != bpp) rt_printf("!! CMP1 says %d-bit, wanted %d-bit (depth not applied, or the copy-out is wrong)\n", hb, bpp);

        /* one-frame lossless MLV: header, the CRXV VIDF, NULL to 4 KiB, then the source as a RAWV block */
        char fn[32];
        snprintf(fn, sizeof(fn), "ML/CX%02d%s.MLV", id, d ? "B" : "A");
        mlv_fps_nom = 25000; mlv_fps_den = 1000;
        mlv_guid = ((uint64_t)rt_us() << 32) ^ (uint64_t)get_ms_clock() * 2654435761u ^ id;
        c_ax1 = c_x0 < RR_OB_LEFT ? RR_OB_LEFT - c_x0 : 0; c_ay1 = c_y0 < RR_OB_TOP ? RR_OB_TOP - c_y0 : 0;
        c_ax2 = c_cw; c_ay2 = c_ch;
        rt_mlv_build_hdr(0, 1);
        uint32_t end = rt_x_pad(stg, r);
        struct rt_vidf rv;
        memset(&rv, 0, sizeof(rv));
        memcpy(rv.type, "RAWV", 4); rv.size = 32 + frame_bytes; rv.frame = 0;
        rv.crop_x = c_x0 & ~7; rv.crop_y = c_y0; rv.pan_x = c_x0; rv.pan_y = c_y0; rv.space = 0;
        memcpy((void *)(stg + end), &rv, sizeof(rv));
        FILE *f = FIO_CreateFile(fn);
        int w1 = -1, w2 = -1, w3 = -1;
        if (f)
        {
            w1 = FIO_WriteFile(f, mlv_hdr, RT_HDR_BYTES);
            w2 = FIO_WriteFile(f, (void *)stg, end + 32);
            w3 = FIO_WriteFile(f, (void *)src, frame_bytes);
            FIO_CloseFile(f);
        }
        int okw = w1 == RT_HDR_BYTES && w2 == (int)(end + 32) && w3 == (int)frame_bytes;
        uint32_t bp100 = (uint32_t)((uint64_t)pay * 800 / ((uint64_t)crop_w * crop_h));
        rt_printf("saved %s: %s (header %d, CRXV record %d + pad to %d, RAWV %d bytes); payload %d bytes = %d.%02d bits/px, %d pct of raw\n",
                  fn, okw ? "ok" : "WRITE FAILED", w1, r, end, w3, pay, bp100 / 100, bp100 % 100, (int)((uint64_t)pay * 100 / frame_bytes));
        if (okw) { saved++; nok++; snprintf(res[d], sizeof(res[d]), "%d: %d.%02dbpp %dms", bpp, bp100 / 100, bp100 % 100, us / 1000); }
        else snprintf(res[d], sizeof(res[d]), "%d: write err", bpp);
        rt_flush();
        if (bpp != 14) rt_pack_restore();
    }
    snprintf(cx_last, sizeof(cx_last), "CX%02d %s%s%s", id, res[0], nd > 1 ? ", " : "", nd > 1 ? res[1] : "");
    rt_printf("RESULT CRX test %d: %d of %d passes saved (%s)\n", id, nok, tried, cx_last);

done:
    irq_armed = 0;
    rt_unhook();
    rt_pack_restore();
    if (began && !inflight)
    {
        int r = crx_rp_end();
        rt_printf("encoder handed back: FreeAllEncBuffer %d\n", r);
        cx_mgr_log("end");
    }
    else if (began) rt_printf("!! encoder state unknown (no FreeAll, buffers kept): restart the camera before taking photos\n");
    if (rt_begun) rt_end();
    if (lv_raw) { call("lv_save_raw", 0); rt_printf("raw tap switched off again\n"); }
    if (!inflight)                      /* an encode in flight may still read the source buffer */
    {
        if (s_src) shoot_free_suite(s_src);
        if (s_stg && !crx_rp_hpc_lost) shoot_free_suite(s_stg);
    }
    rt_unlock();
    rt_printf("done in %d ms, %d file(s) saved\n", get_ms_clock() - t_start, saved);
    rt_flush();
out:
    c_crx = 0;
    cx_runs++;
    NotifyBox(8000, "CRX test: %s", cx_last);
    if (rt_logbuf) free(rt_logbuf);
    rt_logbuf = 0;
    info_led_blink(3, 100, 100);
    rt_busy = 0;
}

/* ---- Memory survey (minimal port of the fork's memsurvey_r.c): what each allocator can give, appended to
 * ML/LOGS/MEMSURV.TXT. No SRM call (CONFIG_MEMORY_SRM_NOT_WORKING); no 1 GB RAM map (unmapped regions can fault on
 * DIGIC 8 with the MMU, see mem.c). Shoot memory is taken whole for a moment and freed at once. ---- */
#define MS_MAXPC 64
struct ms_piece { uint32_t a, n; };

static void ms_task(void *unused)
{
    for (int i = 0; i < 50 && gui_menu_shown(); i++) msleep(100);
    msleep(1000);
    rt_logbuf = malloc(RT_LOGLEN);
    struct ms_piece *pc = malloc(sizeof(*pc) * MS_MAXPC);
    int npc = 0;
    rt_loglen = 0;
    snprintf(rt_logname, sizeof(rt_logname), "ML/LOGS/MEMSURV.TXT");
    if (!rt_logbuf || !pc) { NotifyBox(4000, "Memory survey: out of memory"); goto out; }
    FIO_CreateDirectory("ML/LOGS");

    struct tm now;
    memset(&now, 0, sizeof(now));
    LoadCalendarFromRTC(&now);
    rt_printf("=== RP memory survey " RR_VER " %04d-%02d-%02d %02d:%02d:%02d: lv=%d lv_movie_select=%d (2 = movie) shooting_mode=%d; "
              "raw tap on %d, MEM1 %dx%d\n", now.tm_year + 1900, now.tm_mon + 1, now.tm_mday, now.tm_hour, now.tm_min, now.tm_sec,
              lv ? 1 : 0, lv_movie_select, shooting_mode, MEM(RT_PATH + 0x40), MEM(RT_PATH + 0x10), MEM(RT_PATH + 0x14));

    int tot = 0, fr = 0, mr = 0;
    GetMemoryInformation(&tot, &fr);
    int mre = GetSizeOfMaxRegion(&mr);
    rt_printf("Canon heap (AllocateMemory): total %d KB, free %d KB, largest block %d KB (err %d)\n", tot / 1024, fr / 1024,
              mre ? 0 : mr / 1024, mre);
    rt_printf("ML malloc heap: free %d KB\n", GetFreeMemForMalloc() / 1024);

    uint32_t t0 = get_ms_clock();
    uint32_t contig = 0, full = 0;
    {
        struct memSuite *s = shoot_malloc_suite_contig(0);
        if (s) { contig = s->size; shoot_free_suite(s); }
    }
    uint32_t t1 = get_ms_clock();
    {
        struct memSuite *s = shoot_malloc_suite(0);
        if (s)
        {
            full = s->size;
            for (struct memChunk *c = GetFirstChunkFromSuite(s); c && npc < MS_MAXPC; c = GetNextMemoryChunk(s, c))
            {
                pc[npc].a = (uint32_t)GetMemoryAddressOfMemoryChunk(c);
                pc[npc].n = GetSizeOfMemoryChunk(c);
                npc++;
            }
            shoot_free_suite(s);
        }
    }
    uint32_t t2 = get_ms_clock();
    rt_printf("shoot memory (shoot_malloc / AllocateMemoryResource): largest contiguous %d KB (%d ms), all %d KB in %d pieces (%d ms)\n",
              contig / 1024, t1 - t0, full / 1024, npc, t2 - t1);
    for (int i = 0; i < npc; i++)
        rt_printf("  piece %2d: %08x .. %08x  %6d KB\n", i, pc[i].a, pc[i].a + pc[i].n - 1, pc[i].n / 1024);

    /* frames the recorder could hold (slot = 256-byte MLV prefix + frame, rounded to 4 KiB; whole slots per piece) */
    static const struct { const char *name; uint32_t w, h; } fs[] = {
        { "full 2128x1180", 2128, 1180 }, { "1920x1080", 1920, 1080 }, { "1920x800", 1920, 800 },
    };
    for (int f = 0; f < COUNT(fs); f++)
        for (int bpp = 14; bpp >= 10; bpp -= 2)
        {
            uint32_t slot = (fs[f].w * bpp / 8 * fs[f].h + RT_VIDF_PRE + 4095) & ~4095, n = 0;
            for (int i = 0; i < npc; i++) n += pc[i].n > 4096 ? (pc[i].n - 4096) / slot : 0;
            uint32_t ncap = MIN(n, RT_MEM_CAP / slot);
            rt_printf("  %s %d-bit: slot %d KB, %d frames fit (%d.%d s at 25p), recorder cap %d frames; needs %d MiB/s at 25p\n",
                      fs[f].name, bpp, slot / 1024, n, n / 25, n * 10 / 25 % 10, ncap,
                      (uint32_t)((uint64_t)(fs[f].w * bpp / 8 * fs[f].h) * 25 >> 20));
        }
    rt_printf("not probed: SRM (marked not working on this port), fio_malloc > 20 MB (would ask SRM)\n\n");
    rt_flush();
    NotifyBox(6000, "Memory survey: shoot %d MB (largest %d MB, %d pieces). ML/LOGS/MEMSURV.TXT", full >> 20, contig >> 20, npc);
out:
    if (rt_logbuf) free(rt_logbuf);
    if (pc) free(pc);
    rt_logbuf = 0;
    rt_busy = 0;
}

/* ---- stage 3: Key log (diagnostic): every gui_main_task event for 20 s, then ML/LOGS/KEYS.TXT (appended). Events are
 * stored by the GUI hook (no I/O there) and still passed to Canon unchanged; the RAW video trigger is off meanwhile. ---- */
#define KL_MAX 1024
struct kl_ev { uint32_t t; int type, param, arg; uint32_t obj; uint8_t lv, gs, menu, mode; };
static struct kl_ev *kl_buf;
static volatile int kl_on, kl_n, kl_lost;
static uint32_t kl_t0;

static void kl_add(struct event *e)
{
    int i = kl_n;
    if (!kl_buf || i >= KL_MAX) { kl_lost++; return; }
    struct kl_ev *k = &kl_buf[i];
    k->t = get_ms_clock() - kl_t0; k->type = e->type; k->param = e->param; k->arg = e->arg; k->obj = (uint32_t)e->obj;
    k->lv = lv ? 1 : 0; k->gs = gui_state; k->menu = gui_menu_shown() ? 1 : 0; k->mode = lv_movie_select;
    kl_n = i + 1;
}

/* names from RP gui.h (most copied from the R, unverified on the RP) */
static const char *kl_name(int type, int p)
{
    if (type != 0) return "non-button event";
    switch (p)
    {
        case 0x00: return "main dial left"; case 0x01: return "main dial right";
        case 0x02: return "top dial? (R: 0x02/0x03 + 0x9D)"; case 0x03: return "top dial?";
        case 0x06: return "SET/Q press"; case 0x07: return "SET/Q release"; case 0x08: return "MENU"; case 0x0A: return "INFO";
        case 0x0E: return "PLAY"; case 0x10: return "TRASH"; case 0x15: return "zoom/AF sel press?"; case 0x16: return "zoom/AF sel release?";
        case 0x17: return "zoom in press"; case 0x18: return "zoom in release";
        case 0x1A: return "M-Fn press? (R)"; case 0x1B: return "M-Fn release? (R)";
        case 0x21: return "REC press? (R)"; case 0x22: return "REC release? (R)";
        case 0x35: return "MODE press? (R)"; case 0x36: return "MODE release? (R)";
        case 0x37: return "right"; case 0x39: return "left"; case 0x3B: return "up"; case 0x3D: return "down";
        case 0x81: return "AF-ON press? (R)"; case 0x82: return "AF-ON release? (R)"; case 0x85: return "star press? (R)";
        case 0x9D: return "dial (R: top / mode dial)";
    }
    return "";
}

static void kl_task(void *unused)
{
    for (int i = 0; i < 50 && gui_menu_shown(); i++) msleep(100);
    msleep(300);
    kl_buf = malloc(sizeof(*kl_buf) * KL_MAX);
    rt_logbuf = malloc(RT_LOGLEN);
    if (!kl_buf || !rt_logbuf) { NotifyBox(4000, "Key log: out of memory"); goto out; }
    kl_n = 0; kl_lost = 0; kl_t0 = get_ms_clock();
    kl_on = 1;
    for (int s = 20; s > 0; s--) { NotifyBox(1100, "Key log %d s: press REC, M-Fn, other buttons", s); msleep(1000); }
    kl_on = 0;
    msleep(100);
    rt_loglen = 0;
    FIO_CreateDirectory("ML/LOGS");
    snprintf(rt_logname, sizeof(rt_logname), "ML/LOGS/KEYS.TXT");
    {
        struct tm now;
        memset(&now, 0, sizeof(now));
        LoadCalendarFromRTC(&now);
        rt_printf("=== Key log (RP) " RR_VER ", build %s, %04d-%02d-%02d %02d:%02d:%02d: %d events in 20 s (%d not stored); RAW video %s, "
                  "trigger %d, custom code %x\n", build_version, now.tm_year + 1900, now.tm_mon + 1, now.tm_mday, now.tm_hour, now.tm_min,
                  now.tm_sec, kl_n, kl_lost, rv_enable ? "ON" : "OFF", rv_trig, rv_code);
    }
    rt_printf("hook: handle_gui_event_early (src/gui.c), every gui_main_task event, any type; columns: ms, type, param, arg, obj, "
              "lv, gui_state, ML menu, lv_movie_select (2 = movie)\n");
    for (int i = 0; i < kl_n; i++)
    {
        struct kl_ev *k = &kl_buf[i];
        rt_printf("%6d ms type %d param 0x%02x arg 0x%x obj 0x%x lv %d gs %d menu %d mode %d  %s\n", k->t, k->type, k->param, k->arg,
                  k->obj, k->lv, k->gs, k->menu, k->mode, kl_name(k->type, k->param));
        if (rt_loglen > RT_LOGLEN - 512) rt_flush();
    }
    rt_printf("summary (type 0 only):");
    for (int i = 0; i < kl_n; i++)
    {
        int p = kl_buf[i].param, seen = 0, c = 0;
        if (kl_buf[i].type != 0) continue;
        for (int j = 0; j < i && !seen; j++) seen = kl_buf[j].type == 0 && kl_buf[j].param == p;
        if (seen) continue;
        for (int j = i; j < kl_n; j++) c += kl_buf[j].type == 0 && kl_buf[j].param == p;
        rt_printf(" 0x%02x x%d", p, c);
    }
    rt_printf("\n\n");
    rt_flush();
    NotifyBox(5000, "Key log: %d events -> ML/LOGS/KEYS.TXT", kl_n);
out:
    kl_on = 0;
    msleep(50);
    if (kl_buf) free(kl_buf);
    kl_buf = 0;
    if (rt_logbuf) free(rt_logbuf);
    rt_logbuf = 0;
    rt_busy = 0;
}

/* ---- stage 3: trigger ---- */
static int rv_trig_code(void)
{
    if (rv_trig == TRIG_REC) return 0x21;
    if (rv_trig == TRIG_MFN) return 0x1A;
    if (rv_trig == TRIG_CUSTOM) return rv_code & 0xFF;
    return -1;
}

/* start a clip, or ask the running one to stop. GUI task or menu: no waiting here */
static void rv_toggle(void)
{
    uint32_t old = cli();
    int busy = rt_busy;
    if (!busy) { rt_busy = 1; c_video = 1; rv_stop_req = 0; rv_state = RV_SETUP; }
    sei(old);
    if (busy)
    {
        if (c_video && (rv_state == RV_SETUP || rv_state == RV_REC)) rv_stop_req = 1;
        return;                         /* test / key log / memory survey running, or a clip being saved: ignored */
    }
    rt_last[0] = 0;
    task_create("rv_task", RT_TASK_PRIO, 0x2000, rt_task, 0);
}

/* core hook (src/gui.c, ml_gui_main_task): every event, any type, before ML's handlers and Canon. 0 = swallowed.
 * RAW video ON + movie mode: the trigger's press toggles RAW recording and neither press nor release (press + 1) reaches
 * Canon (no H.264 recording). RAW video OFF, photo mode, key log running, fake (ML) events: untouched. */
int handle_gui_event_early(struct event *e)
{
    if (!e) return 1;
    if (kl_on) { kl_add(e); return 1; }
    if (!rv_enable || e->type != 0 || IS_FAKE(e)) return 1;
    int p = rv_trig_code();
    if (p < 0 || (e->param != p && e->param != p + 1)) return 1;
    if (lv_movie_select != LVMS_ENABLE_MOVIE) return 1;
    if (e->param == p) rv_toggle();
    return 0;
}

/* ---- menu: Movie > RAW rec test (RP) ---- */
static MENU_SELECT_FUNC(rt_select)
{
    if (rt_busy) return;
    rt_busy = 1;
    c_video = 0;
    rt_last[0] = 0;
    gui_stop_menu();
    task_create("rr_task", RT_TASK_PRIO, 0x2000, rt_task, 0);
}

static MENU_SELECT_FUNC(cx_select)
{
    if (rt_busy) return;
    rt_busy = 1;
    cx_last[0] = 0;
    gui_stop_menu();
    task_create("rr_crxtest", RT_TASK_PRIO, 0x2000, cx_test_task, 0);
}

static MENU_UPDATE_FUNC(cx_update)
{
    if (rt_busy) MENU_SET_VALUE("running...");
    else if (cx_last[0]) MENU_SET_VALUE("%s", cx_last);
    else MENU_SET_VALUE("%d runs", cx_runs);
    if (!lv || lv_movie_select != LVMS_ENABLE_MOVIE) MENU_SET_WARNING(MENU_WARN_ADVICE, "Needs movie mode LiveView, movie size FHD.");
}

static MENU_UPDATE_FUNC(rt_crx_update)
{
    if (rt_crx_sel) MENU_SET_WARNING(MENU_WARN_INFO, "Lossless: camera-tested. Run CRX encode test if needed; restart the camera after a TIMEOUT.");
}

static MENU_SELECT_FUNC(ms_select)
{
    if (rt_busy) return;
    rt_busy = 1;
    gui_stop_menu();
    task_create("rr_memsurv", RT_TASK_PRIO, 0x2000, ms_task, 0);
}

static MENU_UPDATE_FUNC(rt_update)
{
    if (rt_busy) MENU_SET_VALUE("running...");
    else if (rt_last[0]) MENU_SET_VALUE("%s", rt_last);
    else MENU_SET_VALUE("%d runs", rt_runs);
    if (!lv || lv_movie_select != LVMS_ENABLE_MOVIE) MENU_SET_WARNING(MENU_WARN_ADVICE, "Needs movie mode LiveView, movie size FHD.");
}

static MENU_UPDATE_FUNC(rt_fmt_update)
{
    if (rt_fmt_sel != FMT_BIN14) MENU_SET_WARNING(MENU_WARN_INFO, "MLV: sets Canon's raw pack unit to ML bit order (and depth), restored after.");
    else MENU_SET_WARNING(MENU_WARN_INFO, "BIN: Canon's 14-bit order, no pack change (PC converter needed).");
}

static struct menu_entry rt_menu[] =
{
    {
        .name   = "RAW rec test (RP)",
        .select = menu_open_submenu,
        .update = rt_update,
        .help   = "Stage 1: frame-synced uncompressed RAW capture test, fixed length (not a recorder yet).",
        .help2  = "Logs to ML/LOGS/RRECnn.TXT, clip ML/RTnn.MLV. Movie mode, Canon size FHD.",
        .children = (struct menu_entry[]) {
            {
                .name   = "Start",
                .select = rt_select,
                .update = rt_update,
                .icon_type = IT_ACTION,
                .help   = "SET, the menu closes, wait for the final RAW rec test box (duration + ~5-10 s). Don't press REC.",
                .help2  = "Freeze: pull the battery, then send ML/LOGS/RRECnn.TXT.",
            },
            {
                .name    = "Duration",
                .priv    = &rt_dur_sel,
                .max     = 3,
                .choices = CHOICES("5 s", "10 s", "20 s", "60 s"),
                .help    = "60 s: for Lossless (continuous). Uncompressed FHD fills the buffer in ~1 s, then drops.",
            },
            {
                .name    = "Crop",
                .priv    = &rt_crop_sel,
                .max     = 2,
                .choices = CHOICES("Full frame", "1920x1080", "1920x800"),
                .help    = "Full frame: whole 2128-px lines from the first active row (2128x1180, active 2088 wide).",
                .help2   = "1920 crops: centred on the active area (x on 64 px).",
            },
            {
                .name    = "Format",
                .priv    = &rt_fmt_sel,
                .max     = 3,
                .choices = CHOICES("MLV 14-bit", "MLV 12-bit", "MLV 10-bit", "BIN 14-bit"),
                .update  = rt_fmt_update,
                .help    = "MLV 12/10-bit: Canon's pack unit outputs fewer bits (EOS R fork method).",
                .help2   = "Lossless: the depth the encoder gets (BIN = 14-bit lossless MLV).",
            },
            {
                .name    = "Compression",
                .priv    = &rt_crx_sel,
                .max     = 1,
                .choices = CHOICES("OFF", "Lossless"),
                .update  = rt_crx_update,
                .help    = "Lossless: Canon's CRX (CR3 lossless) encoder on each copied frame. PC: crx2mlv.py (EOS R fork).",
                .help2   = "Copy source only. 10-bit FHD 25p should stay under the card's ~30 MiB/s.",
            },
            {
                .name    = "Sync",
                .priv    = &rt_sync_sel,
                .max     = 2,
                .choices = CHOICES("auto", "IRQ", "timer"),
                .help    = "auto: frame-end IRQ if the 1 s survey shows it works, else HPTimer polling.",
            },
            {
                .name   = "CRX encode test",
                .select = cx_select,
                .update = cx_update,
                .icon_type = IT_ACTION,
                .help   = "One FHD frame through Canon's CRX encoder at 14-bit and at the Format's depth (Crop as set).",
                .help2  = "Log ML/LOGS/CRXTnn.TXT, frames ML/CXnnA.MLV / CXnnB.MLV (CRXV + RAWV source) for the PC check.",
            },
            {
                .name   = "Memory survey",
                .select = ms_select,
                .icon_type = IT_ACTION,
                .help   = "Read-only: what Canon heap, ML heap and shoot memory can give. ML/LOGS/MEMSURV.TXT.",
                .help2  = "Run in movie mode FHD (and once in photo mode). No SRM call.",
            },
            MENU_EOL,
        },
    },
};

/* ---- menu: Movie > RAW video (RP) (stage 3) ---- */
static MENU_SELECT_FUNC(rv_startstop_select) { rv_toggle(); }

static MENU_SELECT_FUNC(kl_select)
{
    if (rt_busy) return;
    rt_busy = 1;
    gui_stop_menu();
    task_create("rv_keylog", RT_TASK_PRIO, 0x2000, kl_task, 0);
}

/* Canon's movie size / rate as last seen by allirp_rp.c; 1 = known */
static int rv_canon_size(int *fhd, int *r100)
{
    uint32_t w[8];
    if (!alli_rp_movie_setting(w)) return 0;
    *fhd = w[0] == 0 && w[1] == 0; *r100 = w[2];
    return 1;
}

static MENU_UPDATE_FUNC(rv_update)
{
    int fhd = 1, r = 0;
    if (rt_busy && c_video) MENU_SET_RINFO("%s", rv_state == RV_REC ? "RECORDING" : rv_state == RV_SETUP ? "starting" : "saving");
    else if (rv_clips && rt_last[0]) MENU_SET_RINFO("%s", rt_last);
    if (!rv_enable) return;
    if (lv_movie_select != LVMS_ENABLE_MOVIE) { MENU_SET_WARNING(MENU_WARN_ADVICE, "Needs movie mode (mode dial / movie switch), Canon size FHD."); return; }
    if (rv_canon_size(&fhd, &r))
    {
        if (!fhd)
        {
            int n = rv_skip <= 0 ? 4 : rv_skip == RV_SKIP_ADAPT ? 2 : rv_skip;
            MENU_SET_WARNING(MENU_WARN_INFO, "4K: 3608x2008 raw (7.2 MP), 1 frame of %d = %d.%02d fps, %s. Exposure: Canon movie M.",
                             n, r / n / 100, (r / n) % 100, rv_bpp_sel == 1 ? "12-bit REFUSED in 4K" : rv_bpp_sel ? "14-bit" : "10-bit");
            return;
        }
        if (r >= 4900 && !rv_comp) { MENU_SET_WARNING(MENU_WARN_ADVICE, "Canon is at %d.%02dp: lossless needs ~50 MB/s, card ~32: clips will stop. Use 25p.", r / 100, r % 100); return; }
    }
    if (rv_trig == TRIG_MENU) MENU_SET_WARNING(MENU_WARN_INFO, "Trigger: menu only. Start/Stop below. Canon's REC button is untouched.");
    else MENU_SET_WARNING(MENU_WARN_INFO, "Movie mode: the trigger button starts / stops RAW (Canon H.264 off). Code %x, unverified: run Key log.", rv_trig_code());
}

static MENU_UPDATE_FUNC(rv_skip_update)
{
    int fhd = 1, r = 0;
    int is4k = rv_canon_size(&fhd, &r) && !fhd;
    int n = rv_skip <= 0 ? (is4k ? 4 : 1) : rv_skip == RV_SKIP_ADAPT ? 2 : rv_skip;
    if (r > 0 && rv_skip == RV_SKIP_ADAPT) MENU_SET_RINFO("%d.%02d>%d.%02d", r / 2 / 100, (r / 2) % 100, r / 4 / 100, (r / 4) % 100);
    else if (r > 0) MENU_SET_RINFO("%d.%02d fps", r / n / 100, (r / n) % 100);
    if (rv_skip == RV_SKIP_ADAPT) { MENU_SET_WARNING(MENU_WARN_INFO, "1 of 2 until the buffer is nearly full, then 1 of 4; back to 1 of 2 once it drains."); return; }
    if (is4k && n < 3) MENU_SET_WARNING(MENU_WARN_ADVICE, "4K 10-bit lossless ~3.7 MB/frame: 1 of %d needs ~%d MB/s, card ~30: buffer ~1 s.", n, 93 / n);
}

static MENU_UPDATE_FUNC(rv_bpp_update)
{
    if (rv_bpp_sel) MENU_SET_WARNING(MENU_WARN_ADVICE, "12/14-bit lossless need ~37-60 MB/s, over this card (~32): the clip drops or stops.");
}

static MENU_UPDATE_FUNC(rv_comp_update)
{
    if (!rv_comp)
        MENU_SET_WARNING(MENU_WARN_INFO, "Canon CRX lossless: MLV clips, bit-exact encoder.");
    else
        MENU_SET_WARNING(MENU_WARN_ADVICE, "Uncompressed RAW fills the FHD buffer in about 2 s.");
}

static MENU_UPDATE_FUNC(rv_trig_update)
{
    int p = rv_trig_code();
    if (p < 0) MENU_SET_WARNING(MENU_WARN_INFO, "Menu only: use Start/Stop. No button is intercepted.");
    else MENU_SET_WARNING(MENU_WARN_INFO, "Intercepts GUI code %x (press) and %x (release) in movie mode while RAW video is ON.", p, p + 1);
}

static MENU_UPDATE_FUNC(rv_ss_update)
{
    if (rt_busy && c_video) MENU_SET_VALUE("%s", rv_state == RV_REC ? "RECORDING: stop" : rv_state == RV_SETUP ? "starting" : "saving");
    else if (rt_busy) MENU_SET_VALUE("busy (test)");
    else MENU_SET_VALUE("start");
    if (lv_movie_select != LVMS_ENABLE_MOVIE) MENU_SET_WARNING(MENU_WARN_ADVICE, "Needs movie mode LiveView, movie size FHD.");
}

static struct menu_entry rv_menu[] =
{
    {
        .name    = "RAW video (RP)",
        .priv    = &rv_enable,
        .max     = 1,
        .choices = CHOICES("OFF", "ON"),
        .update  = rv_update,
        .help    = "10-bit lossless (Canon CRX) RAW video, MLV. Movie mode, Canon size FHD 23.98/25/29.97 or 4K (1 frame of N).",
        .help2   = "ON: the trigger button starts/stops RAW and Canon's H.264 can't start. Clips ML/Mddthhmm.MLV.",
        .children = (struct menu_entry[]) {
            {
                .name    = "Framing",
                .priv    = &rv_frame,
                .max     = 1,
                .choices = CHOICES("1920x1080", "Open gate 2088x1180"),
                .help    = "1920x1080: centred crop of Canon's FHD raw (~20% more card margin).",
                .help2   = "Open gate: the whole 2128x1180 tap, 40 black columns flagged outside the active area (2088x1180).",
            },
            {
                .name    = "Keep frames",
                .priv    = &rv_skip,
                .max     = 6,
                .choices = CHOICES("Auto", "All", "1 of 2", "1 of 3", "1 of 4", "1 of 5", "1 of 2 > 4"),
                .update  = rv_skip_update,
                .help    = "Records 1 frame of N (silent burst): 25p 4K, 1 of 4 = 6.25 fps of 7.2 MP 10-bit raw.",
                .help2   = "Auto: FHD all, 4K 1 of 4. 1 of 2 > 4: 12.5 fps, 6.25 while the buffer is nearly full.",
            },
            {
                .name    = "Bit depth",
                .priv    = &rv_bpp_sel,
                .max     = 2,
                .choices = CHOICES("10-bit", "12-bit", "14-bit"),
                .update  = rv_bpp_update,
                .help    = "10-bit through Canon's pack unit: 26-30 MB/s lossless at 25p (card writes 30-34).",
                .help2   = "12/14-bit exceed this card: the clip drops or stops after a few seconds.",
            },
            {
                .name    = "Compression",
                .priv    = &rv_comp,
                .max     = 1,
                .choices = CHOICES("Lossless", "OFF"),
                .update  = rv_comp_update,
                .help    = "Lossless: Canon's CRX encoder (bit-exact). PC: outils/crx/crx2mlv.py clip.MLV (parts automatic).",
                .help2   = "OFF: uncompressed MLV/BIN capture. The FHD buffer fills after about 2 s.",
            },
            {
                .name    = "Buffer full",
                .priv    = &rv_full_pol,
                .max     = 1,
                .choices = CHOICES("Stop clip", "Skip frames"),
                .help    = "Stop clip: the first dropped frame ends the clip (every frame up to there is kept, no hole).",
                .help2   = "Skip frames: keeps recording with holes (frame numbers / timestamps show them).",
            },
            {
                .name    = "Trigger",
                .priv    = &rv_trig,
                .max     = 3,
                .choices = CHOICES("REC button", "M-Fn button", "Custom code", "Menu only"),
                .update  = rv_trig_update,
                .help    = "Button that starts/stops RAW in movie mode while ON (codes from the R: REC 0x21, M-Fn 0x1A).",
                .help2   = "Unverified on the RP: run Key log first. Custom: the code below (release = code + 1).",
            },
            {
                .name    = "Custom code",
                .priv    = &rv_code,
                .min     = 0,
                .max     = 0xFF,
                .unit    = UNIT_HEX,
                .help    = "GUI event code of the press, read in ML/LOGS/KEYS.TXT (Trigger = Custom code).",
            },
            {
                .name   = "Start/Stop",
                .select = rv_startstop_select,
                .update = rv_ss_update,
                .icon_type = IT_ACTION,
                .help   = "Starts a clip (the menu closes; ~3 s set-up), or stops the running one. Works with any Trigger.",
                .help2  = "Log ML/LOGS/RAWVnn.TXT. Freeze: pull the battery, then send the log.",
            },
            {
                .name   = "Key log",
                .select = kl_select,
                .icon_type = IT_ACTION,
                .help   = "Diagnostic: every GUI event code for 20 s -> ML/LOGS/KEYS.TXT. Events still reach Canon.",
                .help2  = "Press REC (Canon may record: press again), M-Fn, others, in movie and photo mode.",
            },
            MENU_EOL,
        },
    },
};

static void rt_init(void *unused)
{
    menu_add("Movie", rv_menu, COUNT(rv_menu));
    menu_add("Movie", rt_menu, COUNT(rt_menu));
}

INIT_FUNC(__FILE__, rt_init);
