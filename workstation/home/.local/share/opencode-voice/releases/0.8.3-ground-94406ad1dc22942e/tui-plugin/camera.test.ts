import { expect, test } from "bun:test"
import { decoder, Preview, type Feed, type View } from "./camera"

const still = Buffer.from([0xff,0xd8,7,9,0xff,0xd9])
function rig() {
  let visible = true, clock = 0
  const frames: ((v: Buffer) => void)[] = [], errors: (() => void)[] = [], released: number[] = [], states: View[] = []
  const open: Feed = (frame, error) => {
    const i = frames.push(frame)
    errors.push(error)
    return () => released.push(i)
  }
  const camera = new Preview(() => visible, v => states.push(v), open, () => clock)
  return { camera, frames, errors, released, states, hide: () => visible = false, age: () => clock += 2000 }
}
test("no device on mount, one stream at a time, explicit still closes before handing off", () => {
  const r = rig()
  expect(r.frames.length).toBe(0)
  r.camera.start()
  r.camera.start()
  expect(r.frames.length).toBe(1)
  r.frames[0]!(still)
  expect(r.states.at(-1)!.phase).toBe("preview")
  expect(r.camera.take(b => { expect(r.released).toEqual([1]); return b === still })).toBe(true)
  expect(r.camera.take(() => {throw Error()})).toBe(false)
  expect(r.states.at(-1)!.bytes).toBeUndefined()
})
test("a route change, disposal, disconnect or stale frame never places an image in a different composer", () => {
  for (const end of ["age","stop","route","lost"]) {
    const r = rig()
    r.camera.start()
    r.frames[0]!(still)
    if (end === "age") r.age()
    if (end === "stop") r.camera.stop()
    if (end === "route") r.hide()
    if (end === "lost") r.errors[0]!()
    expect(r.camera.take(() => { throw Error() })).toBeFalse()
    r.frames[0]!(still)
    expect(r.released).toEqual([1])
    expect(r.states.at(-1)!.bytes).toBeUndefined()
  }
})
test("callbacks from an old process cannot stop a later preview or replace its frame", () => {
  const r = rig()
  r.camera.start()
  r.camera.stop()
  r.camera.start()
  r.frames[0]!(still)
  r.errors[0]!()
  expect(r.states.at(-1)).toEqual({phase:"opening"})
  r.errors[1]!()
  expect(r.released).toEqual([1,2])
  expect(r.states.at(-1)!.phase).toBe("error")
})
test("failed startup is cleaned even on synchronous errors", () => {
  let releases = 0
  const camera = new Preview(() => true, () => {}, (_, lost) => { lost(); return () => { releases++ } })
  camera.start()
  expect(camera.active).toBeFalse()
  expect(releases).toBe(1)
})
test("MJPEG accepts arbitrarily split markers and multiple frames and caps oversized frames", () => {
  const frames: Buffer[] = []
  const decode = decoder(b => frames.push(b))
  for (const b of still) decode(Buffer.from([b]))
  decode(Buffer.concat([still, still]))
  expect(frames).toEqual([still,still,still])
  decode(still.subarray(0,2))
  expect(() => decode(Buffer.alloc(2 * 1024 * 1024))).toThrow()
})
test("a synthetic camera goes through the actual ffmpeg encoder and decoder with no device", () => {
  const output = Bun.spawnSync(["/usr/bin/ffmpeg","-nostdin","-v","error","-f","lavfi","-i","testsrc2=s=320x240:r=3","-an","-vf","fps=3,scale=w='min(1280,iw)':h=-2","-frames:v","4","-c:v","mjpeg","-threads","1","-q:v","4","-f","image2pipe","pipe:1"])
  expect(output.exitCode).toBe(0)
  const frames: Buffer[] = []
  const decode = decoder(b => frames.push(b))
  for (let i=0;i<output.stdout.length;i+=257) decode(output.stdout.subarray(i,i+257))
  expect(frames.length).toBe(4)
  expect(frames[0]!.length).toBeGreaterThan(1000)
})

import { packets, captureArgs, cameraArgs } from "./camera"
test("matching packet size and clock survive burst delivery in either order", () => {
  const frames: number[] = []
  const read = packets((bytes, at) => { expect(bytes).toEqual(still); frames.push(at) })
  read.image(Buffer.concat([still, still]))
  read.timing(Buffer.from("0 1000 1/1000 6\n1 112"))
  read.timing(Buffer.from("5 1/1000 6\n2 2000 1/1000 6\n"))
  read.image(still.subarray(0,2))
  read.image(still.subarray(2))
  expect(frames).toEqual([1, 1.125, 2])
  expect(() => read.timing(Buffer.from("4 2100 1/1000 6\n"))).toThrow()
})
test("the deployed FFmpeg invocation emits a capture clock per real JPEG", async () => {
  const output = Bun.spawnSync(["/usr/bin/ffmpeg", ...captureArgs(["-use_wallclock_as_timestamps","1","-f","lavfi","-i","testsrc2=s=320x240:r=30:duration=2,realtime","-frames:v","6"])])
  expect(output.exitCode).toBe(0)
  const stamps: number[] = []
  const read = packets((buf, at) => { expect(buf.length).toBeGreaterThan(1000); stamps.push(at) })
  read.timing(output.stderr)
  read.image(output.stdout)
  expect(stamps).toHaveLength(6)
  for (let i = 1; i < stamps.length; i++) expect(Math.round((stamps[i]! - stamps[i-1]!) * 1000)).toBeGreaterThanOrEqual(98)
  expect(Math.abs(stamps[5]! - Date.now()/1000)).toBeLessThan(2)
})

test("timestamps originate at the device even if the encoder receives frames in a burst", () => {
  const args = cameraArgs("/dev/video-test")
  expect(args.slice(args.indexOf("-timestamps"), args.indexOf("-i"))).toEqual(["-timestamps", "abs"])
  expect(args).not.toContain("-use_wallclock_as_timestamps")
  // No pacing. The original sequence has a real one-second gap in its PTS.
  const input = "testsrc2=s=96x64:r=8:duration=1,setpts=PTS+8000+8*floor(N/4)"
  const output = Bun.spawnSync(["/usr/bin/ffmpeg", ...captureArgs(["-f","lavfi","-i",input])])
  expect(output.exitCode).toBe(0)
  const times: number[] = []
  const read = packets((_, at) => times.push(at))
  read.image(output.stdout)
  read.timing(output.stderr)
  expect(times).toEqual([1000, 1000.125, 1000.25, 1000.375, 1001.5, 1001.625, 1001.75, 1001.875])
})

test("compressed capture is explicit, while raw-only devices retain a bounded fallback", () => {
  const args = cameraArgs("/dev/video-test")
  expect(args.slice(args.indexOf("-input_format"), args.indexOf("-timestamps"))).toEqual([
    "-input_format", "mjpeg", "-video_size", "1280x720", "-framerate", "30", "-thread_queue_size", "12",
  ])
  const raw = cameraArgs("/dev/video-test", false)
  expect(raw).not.toContain("-input_format")
  expect(raw).toContain("abs")
  expect(raw[raw.indexOf("-i") + 1]).toBe("/dev/video-test")
})

test("ten fps sources no longer lose every other picture, slow cameras never get duplicate frames", () => {
  for (const fps of [5, 10, 30]) {
    const output = Bun.spawnSync(["/usr/bin/ffmpeg", ...captureArgs(["-f", "lavfi", "-i",
      `testsrc2=s=96x64:r=${fps}:duration=1,setpts=PTS+1000`])])
    expect(output.exitCode).toBe(0)
    const times: number[] = []
    const read = packets((_, at) => times.push(at))
    read.image(output.stdout)
    read.timing(output.stderr)
    expect(times).toHaveLength(Math.min(fps, 10))
    expect(new Set(times).size).toBe(times.length)
  }
})
