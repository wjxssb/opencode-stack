import fs from "node:fs/promises";
import {createReadStream} from 'node:fs';
import {createHash} from 'node:crypto';
import path from "node:path";
import os from "node:os";
import { fileURLToPath } from "node:url";
import { performance } from "node:perf_hooks";
import {mediaDetailRequest, captureMediaDetail} from './detail.js';
import {
  newTimeline,
  id,
  VisualError,
  checkAbort,
  assertOwner,
} from "../../core/contracts.js";
import { runProcess, sandboxCommand } from "../../core/process.js";
const worker = fileURLToPath(
  new URL("../../../worker/media/sample.py", import.meta.url),
);
const W = 160,
  H = 90,
  MAX_PIXELS = 16_000_000;
const validCodecs = new Set([
  "h264",
  "hevc",
  "vp8",
  "vp9",
  "av1",
  "mpeg4",
  "prores",
  "mjpeg",
  "png",
  "apng",
  "gif",
  "webp",
  "bmp",
  "tiff",
  "ffv1",
  "rawvideo",
  "qtrle",
]);
const number = (v) => {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};
const rational = (v) => {
  if (typeof v !== "string") return number(v);
  const [n, d] = v.split("/").map(Number);
  return d ? n / d : null;
};
function boundedInt(value, fallback, min, max, name) {
  value ??= fallback;
  if (!Number.isSafeInteger(value) || value < min || value > max)
    throw new VisualError(
      "INVALID_MEDIA_INPUT",
      `${name} must be an integer in ${min}..${max}`,
    );
  return value;
}
function failure(error, stage) {
  if (
    error instanceof VisualError &&
    [
      "CANCELLED",
      "WORKER_TIMEOUT",
      "WORKER_OUTPUT_LIMIT",
      "STORE_QUOTA",
      "SESSION_QUOTA",
      "JOB_QUOTA",
      "STORE_BUSY",
      "ARTIFACT_TOO_LARGE",
    ].includes(error.code)
  )
    return error;
  const detail = error?.details?.stderr ?? error.message ?? String(error);
  const unsupported =
    /decoder.*not found|unknown decoder|unsupported codec|no decoder|not currently supported/.test(
      detail.toLowerCase(),
    );
  return new VisualError(
    unsupported
      ? "MEDIA_CODEC_UNSUPPORTED"
      : stage === "probe"
        ? "MEDIA_MALFORMED"
        : "MEDIA_DECODE_FAILED",
    `Media ${stage} failed: ${String(detail).slice(0, 450)}`,
    "recoverable",
  );
}
function normalizeProbe(raw) {
  const videos = (raw.streams ?? []).filter(
      (s) => s.codec_type === "video" && s.disposition?.attached_pic !== 1,
    ),
    video = videos[0];
  if (!video)
    throw new VisualError(
      "MEDIA_NO_VIDEO",
      "The file contains no displayable image/video stream",
      "recoverable",
    );
  if (!validCodecs.has(video.codec_name))
    throw new VisualError(
      "MEDIA_CODEC_UNSUPPORTED",
      `Video codec ${video.codec_name ?? "unknown"} is not qualified`,
      "recoverable",
    );
  const width = number(video.width),
    height = number(video.height);
  if (!width || !height || width * height > MAX_PIXELS)
    throw new VisualError(
      "MEDIA_DIMENSIONS_LIMIT",
      "Decoded dimensions exceed the 16 million pixel budget",
      "degraded",
    );
  const rotation =
    number(
      video.side_data_list?.find((x) => x.rotation !== undefined)?.rotation ??
        video.tags?.rotate,
    ) ?? 0;
  const angle = ((rotation % 360) + 360) % 360;
  const swap = Math.abs(angle - 90) < 0.001 || Math.abs(angle - 270) < 0.001;
  const duration = number(video.duration) ?? number(raw.format?.duration);
  const startPts=number(video.start_pts), timebase=video.time_base?.match(/^(\d+)\/(\d+)$/);
  return {
    duration_ms: duration === null ? null : Math.max(0, duration * 1000),
    width,
    height,
    display_width: swap ? height : width,
    display_height: swap ? width : height,
    rotation,
    fps: rational(video.avg_frame_rate) ?? rational(video.r_frame_rate),
    timebase: video.time_base ?? null,
    start_pts:startPts,
    frame_count:
      video.nb_frames && Number.isSafeInteger(Number(video.nb_frames))
        ? Number(video.nb_frames)
        : null,
    codec: video.codec_name,
    format: raw.format?.format_name ?? null,
    video_stream_index: video.index,
    start_pts_ms:
      Number.isSafeInteger(startPts) && timebase && Number(timebase[2]) ? startPts*1000*Number(timebase[1])/Number(timebase[2]) : 1000 * (number(video.start_time) ?? number(raw.format?.start_time) ?? 0),
    streams: (raw.streams ?? []).slice(0, 64).map((s) => ({
      index: s.index,
      type: s.codec_type,
      codec: s.codec_name ?? null,
      width: s.width ?? null,
      height: s.height ?? null,
      channels: s.channels ?? null,
      sample_rate: number(s.sample_rate),
      timebase: s.time_base ?? null,
      language: s.tags?.language ?? null,
    })),
    audio_streams: (raw.streams ?? []).filter((s) => s.codec_type === "audio")
      .length,
    subtitle_streams: (raw.streams ?? []).filter(
      (s) => s.codec_type === "subtitle",
    ).length,
    streams_omitted: Math.max(0, (raw.streams ?? []).length - 64),
  };
}
export async function captureMedia(
  spec,
  { store, owner, signal, progress = () => {}, onProcess } = {},
) {
  assertOwner(owner);
  checkAbort(signal);
  if (!spec?.source?.path || !path.isAbsolute(spec.source.path))
    throw new VisualError(
      "MEDIA_PATH_REQUIRED",
      "A resolved absolute media source path is required",
    );
  if (!store?.putArtifact)
    throw new VisualError(
      "STORE_REQUIRED",
      "Media capture requires the shared artifact store",
    );
  const maxFrames = boundedInt(spec.max_frames, 48, 2, 240, "max_frames"),
    maxDecode = boundedInt(
      spec.max_decode_frames,
      1800,
      2,
      3600,
      "max_decode_frames",
    ),
    maxDuration = boundedInt(
      spec.max_duration_ms,
      60000,
      100,
      60000,
      "max_duration_ms",
    ),
    timeout = boundedInt(spec.timeout_ms, 60000, 100, 60000, "timeout_ms"),
    maxBytes = boundedInt(
      spec.max_evidence_bytes,
      64 * 1024 * 1024,
      10000,
      64 * 1024 * 1024,
      "max_evidence_bytes",
    );
  const detail = mediaDetailRequest(spec, {maxFrames,maxDecode,maxDuration});
  const sourcePath = await fs.realpath(spec.source.path),
    stat = await fs.stat(sourcePath);
  if (!stat.isFile() || stat.size < 1 || stat.size > 512 * 1024 * 1024)
    throw new VisualError(
      "MEDIA_INPUT_LIMIT",
      "Media must be a nonempty regular file no larger than 512 MiB",
      "degraded",
    );
  if (spec.source.bytes !== undefined && stat.size !== spec.source.bytes)
    throw new VisualError(
      "SOURCE_CHANGED",
      "Media size changed after resolution",
      "recoverable",
    );
  const timeline = newTimeline({ ...spec.source, path: sourcePath }, owner),
    started = performance.now(),
    deadline = started + timeout,
    local = new AbortController(),
    timer = setTimeout(() => local.abort(), timeout),
    combined = signal ? AbortSignal.any([signal, local.signal]) : local.signal;
  let temp,
    artifactBytes = 0;
  const resources = [];
  const warn = (code, message, details = {}) =>
    timeline.warnings.push({ code, message, ...details });
  const left = () =>
    Math.max(1, Math.min(60000, Math.floor(deadline - performance.now())));
  const report = async (phase) => {
    checkAbort(combined);
    await progress({ phase, source_kind: "media" });
  };
  async function command(
    executable,
    args,
    {
      input,
      maxOutput = 4 * 1024 * 1024,
      readOnly = [],
      stage = "decode",
    } = {},
  ) {
    const cmd = sandboxCommand(
      "/usr/bin/prlimit",
      [
        "--as=1073741824",
        "--cpu=45",
        "--fsize=67108864",
        "--nofile=128",
        "--",
        "/usr/bin/time",
        "-f",
        "OVR_USAGE:%U:%S:%M",
        executable,
        ...args,
      ],
      {
        readOnly: [
          sourcePath,
          "/etc/alternatives",
          "/etc/ld.so.cache",
          ...readOnly,
        ],
        writable: temp ? [temp] : [],
      },
    );
    try {
      const result = await runProcess(cmd.executable, cmd.args, {
        signal: combined,
        timeoutMs: left(),
        maxOutput,
        input,
        cwd: "/",
        onSpawn: onProcess,
      });
      const usage = result.stderr.match(/OVR_USAGE:([\d.]+):([\d.]+):(\d+)/);
      if (usage)
        resources.push({
          stage,
          user_seconds: Number(usage[1]),
          system_seconds: Number(usage[2]),
          peak_rss_kib: Number(usage[3]),
        });
      return result;
    } catch (e) {
      throw failure(e, stage);
    }
  }
  const probeArgs = [
    "-v",
    "error",
    "-threads",
    "1",
    "-protocol_whitelist",
    "file,pipe",
    "-print_format",
    "json",
  ];
  const ffArgs = [
    "-nostdin",
    "-hide_banner",
    "-loglevel",
    "error",
    "-threads",
    "1",
    "-filter_threads",
    "1",
    "-filter_complex_threads",
    "1",
    "-hwaccel",
    "none",
    "-protocol_whitelist",
    "file,pipe",
  ];
  async function artifact(buffer, mime) {
    if (artifactBytes + buffer.length > maxBytes)
      throw new VisualError(
        "MEDIA_EVIDENCE_BUDGET",
        "Media evidence byte budget exhausted",
        "degraded",
        { bytes: artifactBytes, maxBytes },
      );
    const ref = await store.putArtifact(buffer, mime);
    artifactBytes += buffer.length;
    return ref;
  }
  try {
    await report("probe");
    const probeRaw = JSON.parse(
      (
        await command(
          "/usr/bin/ffprobe",
          [...probeArgs, "-show_streams", "-show_format", sourcePath],
          { stage: "probe" },
        )
      ).stdout,
    );
    const probe = normalizeProbe(probeRaw);
    timeline.source.media = probe;
    timeline.metrics.media = {
      probe,
      decoder: "ffmpeg_cpu",
      network: "sandbox_unshared",
      gpu: "disabled_no_devices",
      status: "complete",
    };
    timeline.snapshots.push({
      t_ms: 0,
      checkpoint: "media_metadata",
      media: probe,
      elements: [],
    });
    if (probe.streams_omitted)
      warn("MEDIA_STREAM_BUDGET", "Stream metadata truncated", {
        omitted: probe.streams_omitted,
      });
    temp = await fs.mkdtemp(path.join(os.tmpdir(), "ovr-media-"));
    if (detail) {
      const hash=createHash('sha256');
      for await (const chunk of createReadStream(sourcePath)) {checkAbort(combined);hash.update(chunk);}
      const sourceHash=hash.digest('hex');
      if(spec.source.sha256 && spec.source.sha256!==sourceHash)throw new VisualError('SOURCE_CHANGED','Media no longer matches its resolved source hash','recoverable');
      timeline.source.sha256=sourceHash;
      const result=await captureMediaDetail(detail, {spec,probe,timeline,sourcePath,temp,command,artifact,probeArgs,ffArgs,worker,maxDecode,maxDuration,signal:combined,progress,resources});
      const endStat=await fs.stat(sourcePath);
      if(endStat.size!==stat.size || endStat.mtimeMs!==stat.mtimeMs || endStat.ino!==stat.ino)throw new VisualError('SOURCE_CHANGED','Media changed while source detail was being captured','recoverable');
      return result;
    }
    await report("native_pts");
    const frameRaw = JSON.parse(
      (
        await command(
          "/usr/bin/ffprobe",
          [
            ...probeArgs,
            "-select_streams",
            String(probe.video_stream_index),
            "-read_intervals",
            `%+${maxDuration / 1000}`,
            "-show_frames",
            "-show_entries",
            "frame=best_effort_timestamp_time,pts_time,pkt_duration_time,key_frame,pict_type",
            sourcePath,
          ],
          { stage: "timestamps", maxOutput: 2 * 1024 * 1024 },
        )
      ).stdout,
    );
    const allFrames = frameRaw.frames ?? [];
    if (!allFrames.length)
      throw new VisualError(
        "MEDIA_NO_FRAMES",
        "Decoder produced no video frames",
        "recoverable",
      );
    let selectedMetadata = allFrames.slice(0, maxDecode);
    const rawFile = path.join(temp, "frames.gray");
    await report("thumbnail_decode");
    await command("/usr/bin/ffmpeg", [
      ...ffArgs,
      "-i",
      sourcePath,
      "-map",
      `0:${probe.video_stream_index}`,
      "-an",
      "-sn",
      "-dn",
      "-t",
      String(maxDuration / 1000),
      "-frames:v",
      String(maxDecode),
      "-vf",
      `scale=${W}:${H}:flags=area,format=gray`,
      "-fps_mode",
      "passthrough",
      "-threads:v",
      "1",
      "-f",
      "rawvideo",
      "-y",
      rawFile,
    ]);
    const rawBytes = (await fs.stat(rawFile)).size,
      decodedCount = rawBytes / (W * H);
    if (!Number.isInteger(decodedCount) || !decodedCount)
      throw new VisualError(
        "MEDIA_NO_FRAMES",
        "Decoded thumbnail stream is empty or truncated",
        "recoverable",
      );
    if (decodedCount !== selectedMetadata.length) {
      const common = Math.min(decodedCount, selectedMetadata.length);
      warn(
        "MEDIA_PTS_ALIGNMENT",
        "Frame probe and decode counts differed; only aligned prefix is retained",
        {
          probe_count: selectedMetadata.length,
          decoded_count: decodedCount,
          retained: common,
        },
      );
      selectedMetadata = selectedMetadata.slice(0, common);
      await fs.truncate(rawFile, common * W * H);
    }
    let ptsFallback = 0,
      prior = -Infinity;
    const sourcePts = selectedMetadata.map((f, index) => {
      let value = number(f.best_effort_timestamp_time) ?? number(f.pts_time);
      if (value === null) {
        ptsFallback++;
        value = index / Math.max(1, probe.fps ?? 25);
      }
      value *= 1000;
      if (value < prior)
        throw new VisualError(
          "MEDIA_PTS_ORDER",
          "Decoder timestamps are not monotonic",
          "recoverable",
        );
      prior = value;
      return value;
    });
    const origin = sourcePts[0],
      pts = sourcePts.map((v) => Math.max(0, v - origin));
    if (ptsFallback)
      warn(
        "MEDIA_PTS_FALLBACK",
        "Some source timestamps were unavailable; explicit frame-rate fallback used",
        { count: ptsFallback },
      );
    if (allFrames.length > maxDecode)
      warn("MEDIA_DECODE_BUDGET", "Native decoded frame budget exhausted", {
        available: allFrames.length,
        retained: pts.length,
        omitted: allFrames.length - maxDecode,
      });
    if (probe.duration_ms !== null && probe.duration_ms > maxDuration)
      warn(
        "MEDIA_DURATION_BUDGET",
        "Only a bounded source prefix was observed",
        {
          source_duration_ms: probe.duration_ms,
          captured_limit_ms: maxDuration,
        },
      );
    await report("adaptive_sampling");
    const plan = JSON.parse(
      (
        await command("/usr/bin/python3", [worker], {
          input: JSON.stringify({
            path: rawFile,
            width: W,
            height: H,
            display_width: probe.display_width,
            display_height: probe.display_height,
            pts_ms: pts,
            max_frames: maxFrames,
          }),
          readOnly: [path.dirname(worker)],
          maxOutput: 2 * 1024 * 1024,
          stage: "adaptive analysis",
        })
      ).stdout,
    );
    if (plan.metrics.candidate_frames > maxFrames)
      warn(
        "MEDIA_FRAME_BUDGET",
        "Adaptive candidate frames exceed evidence frame budget",
        {
          candidate_frames: plan.metrics.candidate_frames,
          retained: plan.selected.length,
          important_event_retention: plan.metrics.important_event_retention,
        },
      );
    if (plan.metrics.segments_omitted || plan.metrics.scene_changes_omitted)
      warn("MEDIA_TEMPORAL_METADATA_BUDGET", "Temporal metadata bounded", {
        segments_omitted: plan.metrics.segments_omitted,
        scene_changes_omitted: plan.metrics.scene_changes_omitted,
      });
    await report("selected_frame_decode");
    const expression = plan.selected.map((x) => `eq(n\\,${x.index})`).join("+");
    await command("/usr/bin/ffmpeg", [
      ...ffArgs,
      "-i",
      sourcePath,
      "-map",
      `0:${probe.video_stream_index}`,
      "-an",
      "-sn",
      "-dn",
      "-t",
      String(maxDuration / 1000),
      "-vf",
      `select='${expression}',scale=w='min(1280,iw)':h='min(1280,ih)':force_original_aspect_ratio=decrease`,
      "-fps_mode",
      "passthrough",
      "-threads:v",
      "1",
      "-frames:v",
      String(plan.selected.length),
      "-q:v",
      "3",
      "-f",
      "image2",
      path.join(temp, "frame-%04d.jpg"),
    ]);
    const selectedPaths = plan.selected.map((_, i) =>
      path.join(temp, `frame-${String(i + 1).padStart(4, "0")}.jpg`),
    );
    const dimensions = JSON.parse(
      (
        await command("/usr/bin/python3", [worker], {
          input: JSON.stringify({
            operation: "dimensions",
            paths: selectedPaths,
          }),
          readOnly: [path.dirname(worker)],
          stage: "rendered dimensions",
        })
      ).stdout,
    );
    for (let i = 0; i < plan.selected.length; i++) {
      checkAbort(combined);
      const sample = plan.selected[i],
        frameBytes = await fs.readFile(
          path.join(temp, `frame-${String(i + 1).padStart(4, "0")}.jpg`),
        );
      const ref = await artifact(frameBytes, "image/jpeg"),
        frame = {
          id: id("fr"),
          t_ms: sample.t_ms,
          source_pts_ms: sourcePts[sample.index],
          source_frame_index: sample.index,
          artifact: ref,
          width: dimensions[i].width,
          height: dimensions[i].height,
          source_width: probe.display_width,
          source_height: probe.display_height,
          capture_mode: "media_adaptive",
          sampling_reasons: sample.reasons,
          ...(i === 0
            ? { checkpoint: "media_start" }
            : i === plan.selected.length - 1
              ? { checkpoint: "media_end" }
              : {}),
        };
      timeline.frames.push(frame);
      const evidence = {
        id: id("ve"),
        timeline_id: timeline.id,
        t_ms: frame.t_ms,
        frame_id: frame.id,
        artifact: ref,
        confidence: 1,
        method: "decoded_native_pts_frame",
      };
      timeline.evidence.push(evidence);
      timeline.keyframes.push({
        frame_id: frame.id,
        t_ms: frame.t_ms,
        artifact: ref,
        evidence_id: evidence.id,
        reasons: sample.reasons,
      });
    }
    const nearest = (t) =>
      timeline.frames.reduce(
        (best, f) =>
          Math.abs(f.t_ms - t) < Math.abs(best.t_ms - t) ? f : best,
        timeline.frames[0],
      );
    for (const scene of plan.scene_changes) {
      const frame = nearest(scene.end_ms),
        ev = timeline.evidence.find((e) => e.frame_id === frame.id);
      timeline.events.push({
        id: id("ev"),
        t_ms: scene.end_ms,
        type: "media.scene_change",
        data: {
          change_ratio: scene.change_ratio,
          mean_luma_delta: scene.mean_luma_delta,
          bbox: scene.bbox,
          method: "native_frame_luma_threshold",
          evidence_id: ev.id,
          evidence_alignment: "nearest_retained_frame",
          evidence_distance_ms: Math.abs(frame.t_ms - scene.end_ms),
        },
      });
    }
    timeline.motion_segments = plan.segments.map((seg) => {
      const a = nearest(seg.start_ms),
        b = nearest(seg.end_ms);
      return {
        ...seg,
        duration_ms: seg.end_ms - seg.start_ms,
        frame_ids: [a.id, b.id],
        evidence: [
          ...new Set(
            [a, b].map(
              (f) => timeline.evidence.find((e) => e.frame_id === f.id).id,
            ),
          ),
        ],
        detection_methods: ["native_frame_luma_and_roi"],
      };
    });
    // Exact original short source evidence, never mislabel a transcoded derivative as original.
    const shortSource =
      (probe.duration_ms === null && selectedMetadata.length === 1) ||
      (probe.duration_ms ?? pts.at(-1)) <= 15000;
    if (
      shortSource &&
      stat.size <= Math.min(8 * 1024 * 1024, maxBytes - artifactBytes)
    ) {
      const ref = await artifact(
        await fs.readFile(sourcePath),
        spec.source.mime ?? "application/octet-stream",
      );
      if (spec.source.sha256 && ref.sha256 !== spec.source.sha256)
        throw new VisualError(
          "SOURCE_CHANGED",
          "Original media no longer matches the resolved source hash",
          "recoverable",
        );
      timeline.evidence.push({
        id: id("ve"),
        timeline_id: timeline.id,
        t_ms: 0,
        artifact: ref,
        confidence: 1,
        method: "exact_original_short_media",
        source_sha256: spec.source.sha256 ?? ref.sha256,
      });
      timeline.metrics.media.original_clip = {
        status: "retained_exact",
        artifact: ref,
        duration_ms: probe.duration_ms,
      };
    } else {
      const clip = path.join(temp, "source-excerpt.mkv");
      try {
        await command(
          "/usr/bin/ffmpeg",
          [
            ...ffArgs,
            "-i",
            sourcePath,
            "-map",
            `0:${probe.video_stream_index}`,
            "-an",
            "-sn",
            "-dn",
            "-t",
            "3",
            "-c:v",
            "copy",
            "-f",
            "matroska",
            "-y",
            clip,
          ],
          { stage: "original clip" },
        );
        const clipSize = (await fs.stat(clip)).size;
        if (clipSize > Math.min(8 * 1024 * 1024, maxBytes - artifactBytes))
          throw new VisualError(
            "MEDIA_CLIP_BUDGET",
            "Original packet clip exceeds retained byte budget",
            "degraded",
          );
        const ref = await artifact(await fs.readFile(clip), "video/x-matroska");
        timeline.evidence.push({
          id: id("ve"),
          timeline_id: timeline.id,
          t_ms: 0,
          artifact: ref,
          confidence: 1,
          method: "original_packets_short_clip",
          clip: {
            start_ms: 0,
            requested_duration_ms: 3000,
            encoding: "stream_copy_no_reencoding",
          },
        });
        timeline.metrics.media.original_clip = {
          status: "retained_packet_excerpt",
          artifact: ref,
          requested_duration_ms: 3000,
        };
      } catch (e) {
        if (
          combined.aborted ||
          ["STORE_QUOTA", "SESSION_QUOTA", "JOB_QUOTA"].includes(e.code)
        )
          throw e;
        warn(
          "MEDIA_ORIGINAL_CLIP_BUDGET",
          "A bounded original packet excerpt could not be retained",
          {
            reason: e.code ?? "MEDIA_CLIP_UNAVAILABLE",
            source_bytes: stat.size,
            source_duration_ms: probe.duration_ms,
          },
        );
        timeline.metrics.media.original_clip = {
          status: "omitted_budget_or_unsupported_mux",
          max_bytes: 8 * 1024 * 1024,
          max_duration_ms: 3000,
        };
      }
    }
    timeline.metrics.media = {
      ...timeline.metrics.media,
      ...plan.metrics,
      source_first_pts_ms: origin,
      roi_coordinate_space: "source_display_pixels",
      sampled_duration_ms: pts.at(-1),
      pts_fallback_frames: ptsFallback,
      pts: pts.slice(0, 3600),
      coverage: {
        mode:'adaptive-overview',source_relative_interval_ms:[0,maxDuration],
        native_frames_considered:pts.length,selected_native_frames:plan.selected.length,
        selected_frame_indices:plan.selected.map(f=>f.index),
        selected_timestamps_ms:plan.selected.map(f=>f.t_ms),
        unselected_native_frames:pts.length-plan.selected.length,
        all_native_frames_in_requested_interval:plan.selected.length===pts.length && allFrames.length<=maxDecode,
        model_reviewed:'NOT_ASSESSED',unobserved_source_intervals:'OUTSIDE_BOUNDED_PREFIX_NOT_ASSESSED',
      },
      segments: plan.segments,
      scene_changes: plan.scene_changes,
      artifact_bytes: artifactBytes,
      decoder_children_cpu_seconds: Number(
        resources
          .reduce((s, r) => s + r.user_seconds + r.system_seconds, 0)
          .toFixed(3),
      ),
      decoder_peak_rss_kib: Math.max(
        0,
        ...resources.map((r) => r.peak_rss_kib),
      ),
      worker_resources: resources,
      decode_thumbnail_bytes: rawBytes,
      wall_time_ms: Math.round(performance.now() - started),
      limitations: [
        "Motion/scene metrics describe 160x90 luma thumbnails, not semantic quality.",
        "Source timestamps are retained; no fixed 1 FPS resampling is used.",
        "Unobserved suffixes and budget omissions are explicit warnings.",
      ],
      status: timeline.warnings.length ? "degraded" : "complete",
    };
    const endStat = await fs.stat(sourcePath);
    if (
      endStat.size !== stat.size ||
      endStat.mtimeMs !== stat.mtimeMs ||
      endStat.ino !== stat.ino
    )
      throw new VisualError(
        "SOURCE_CHANGED",
        "Media changed while it was being captured",
        "recoverable",
      );
    timeline.end_time = new Date().toISOString();
    return timeline;
  } catch (error) {
    const e =
      local.signal.aborted && !signal?.aborted
        ? new VisualError(
            "MEDIA_TIMEOUT",
            "Media capture exceeded its deadline",
            "recoverable",
          )
        : error;
    timeline.end_time = new Date().toISOString();
    timeline.metrics.media = {
      ...timeline.metrics.media,
      status: "partial",
      artifact_bytes: artifactBytes,
      wall_time_ms: Math.round(performance.now() - started),
    };
    if(detail && timeline.metrics.media.coverage){timeline.metrics.media.coverage.status='PARTIAL';timeline.frames.sort((a,b)=>a.t_ms-b.t_ms);timeline.evidence.sort((a,b)=>a.t_ms-b.t_ms);}
    if (timeline.frames.length && e.code!=='SOURCE_CHANGED') {
      timeline.warnings.push({
        code: e.code ?? "MEDIA_FAILED",
        message: "Capture stopped; retained frames are partial evidence",
      });
      e.partial_timeline = timeline;
    }
    throw e;
  } finally {
    clearTimeout(timer);
    if (temp) await fs.rm(temp, { recursive: true, force: true });
  }
}
export { normalizeProbe };
