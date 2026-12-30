import { once } from "node:events";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type IncomingHttpHeaders } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { blenderPost, startBlender, stopBlender } from "../bootstrap.js";

const route = "/generate/image_to_3d";
const image = Buffer.from("reference image");
const work = mkdtempSync(join(tmpdir(), "blender-agent-generate-"));
const imagePath = join(work, "photo.png");

async function startWithBackend(backend: string, endpoint = "", key = "") {
  vi.stubEnv("BLENDER_AGENT_IMG23D_BACKEND", backend);
  vi.stubEnv("BLENDER_AGENT_IMG23D_ENDPOINT", endpoint);
  vi.stubEnv("BLENDER_AGENT_IMG23D_KEY", "");
  vi.stubEnv("MESHY_API_KEY", key);
  vi.stubEnv("BLENDER_AGENT_ALLOW_EXEC_PYTHON", key ? "1" : "0");
  try {
    await startBlender();
  } finally {
    vi.unstubAllEnvs();
  }
}

describe("generate_image_to_3d", () => {
  const requests: { method?: string; url?: string; headers: IncomingHttpHeaders; body: string }[] = [];
  let endpoint: string;
  let glb: Buffer;
  let download: Buffer;
  let taskStatus: string;
  let includeOutput: boolean;
  let submitStatus: number;
  const server = createServer(async (req, res) => {
    let body = "";
    for await (const chunk of req) body += String(chunk);
    requests.push({ method: req.method, url: req.url, headers: req.headers, body });
    if (req.url === "/model.glb") {
      res.end(download);
      return;
    }
    res.setHeader("Content-Type", "application/json");
    res.setHeader("Retry-After", "1");
    if (req.url === "/openapi/v2/image-to-3d") {
      res.statusCode = submitStatus;
      res.end(JSON.stringify({ id: "task-123", status: "PENDING" }));
    } else if (req.url === "/openapi/v2/tasks/task-123") {
      res.end(JSON.stringify({
        status: taskStatus,
        output: includeOutput ? { model_urls: { glb: `${endpoint}/model.glb` } } : null,
      }));
    } else {
      res.writeHead(404).end();
    }
  });

  beforeAll(async () => {
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    endpoint = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    writeFileSync(imagePath, image);
    await startWithBackend(" MeShY ", `${endpoint}/`, "test-key");
    expect((await blenderPost("/object/create", { type: "CUBE", name: "Source" })).ok).toBe(true);
    const filepath = join(work, "source.glb");
    expect((await blenderPost("/export/gltf", { filepath, objectNames: ["Source"], exportFormat: "GLB" })).ok).toBe(true);
    glb = readFileSync(filepath);
  });

  afterAll(async () => {
    await stopBlender();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });

  beforeEach(() => {
    requests.length = 0;
    download = glb;
    taskStatus = "SUCCEEDED";
    includeOutput = true;
    submitStatus = 202;
  });

  it("submits a v2 task, polls it and imports the downloaded GLB", async () => {
    expect((await blenderPost("/collection/create", { name: "Generated" })).ok).toBe(true);
    expect((await blenderPost("/object/set_mode", { objectName: "Source", mode: "EDIT" })).ok).toBe(true);
    const result = await blenderPost(route, {
      imagePath, name: "GeneratedMesh", importInto: "Generated", targetPolycount: 1000, removeBackground: true,
    });
    expect(result).toMatchObject({
      ok: true,
      data: { backend: "meshy", taskId: "task-123", importedObjects: ["GeneratedMesh"] },
      refs: { objectNames: ["GeneratedMesh"] },
      warnings: [expect.stringContaining("does not support removeBackground")],
    });
    expect(requests.map(({ method, url }) => [method, url])).toEqual([
      ["POST", "/openapi/v2/image-to-3d"], ["GET", "/openapi/v2/tasks/task-123"], ["GET", "/model.glb"],
    ]);
    const manifest = readFileSync(new URL("../../../BlenderAgent/blender_manifest.toml", import.meta.url), "utf8");
    const version = manifest.match(/^version = "([^"]+)"/m)?.[1];
    expect(version).toBeDefined();
    for (const request of requests) expect(request.headers["user-agent"]).toBe(`mcp-blender-agent/${version}`);
    expect(requests.map(({ headers }) => headers.authorization)).toEqual(["Bearer test-key", "Bearer test-key", undefined]);
    expect(JSON.parse(requests[0].body)).toEqual({
      image_url: `data:image/png;base64,${image.toString("base64")}`,
      ai_model: "latest",
      should_texture: true,
      texture_model: "meshy-7",
      should_remesh: true,
      target_polycount: 1000,
    });
    expect((await blenderPost("/object/get_info", { objectName: "GeneratedMesh" })).data).toMatchObject({
      collections: ["Generated"],
      mesh: { vertices: expect.any(Number) },
    });
    const state = await blenderPost("/exec/python", {
      code: "print(bpy.context.mode, bpy.context.active_object.name, [o.name for o in bpy.context.selected_objects])",
    });
    expect(state.data).toMatchObject({ stdout: "EDIT_MESH Source ['Source']\n" });
    expect((await blenderPost("/object/set_mode", { objectName: "Source", mode: "OBJECT" })).ok).toBe(true);
  });

  it.each(["FAILED", "CANCELED", "EXPIRED"])("returns a structured error for %s tasks", async (status) => {
    taskStatus = status;
    expect(await blenderPost(route, { imagePath })).toMatchObject({
      ok: false, errorCode: "OPERATOR_FAILED", message: expect.stringContaining(status),
    });
    expect(requests).toHaveLength(2);
    expect(JSON.parse(requests[0].body)).not.toHaveProperty("target_polycount");
  });

  it("reports a successful task with no GLB", async () => {
    includeOutput = false;
    expect(await blenderPost(route, { imagePath })).toMatchObject({ ok: false, errorCode: "OPERATOR_FAILED" });
    expect(requests).toHaveLength(2);
  });

  it("reports HTTP failures without a download attempt", async () => {
    submitStatus = 401;
    expect(await blenderPost(route, { imagePath })).toMatchObject({
      ok: false, errorCode: "OPERATOR_FAILED", message: expect.stringContaining("HTTP 401"),
    });
    expect(requests).toHaveLength(1);
  });

  it("reports an invalid GLB without keeping imported objects", async () => {
    download = Buffer.from("not a GLB");
    const before = await blenderPost("/object/list", {});
    expect(await blenderPost(route, { imagePath })).toMatchObject({ ok: false, errorCode: "IMPORT_FAILED" });
    expect((await blenderPost("/object/list", {})).data).toEqual(before.data);
  });

  it("reports an exhausted polling deadline", async () => {
    const module = "from BlenderAgent.handlers import generate";
    const setDeadline = (seconds: number) =>
      blenderPost("/exec/python", { code: `${module}\ngenerate._MESHY_TIMEOUT = ${seconds}` });
    expect((await setDeadline(0.25)).ok).toBe(true);
    try {
      expect(await blenderPost(route, { imagePath })).toMatchObject({ ok: false, errorCode: "BLENDER_TIMEOUT" });
      expect(requests.map(({ url }) => url)).toEqual(["/openapi/v2/image-to-3d"]);
    } finally {
      await setDeadline(840);
    }
  });
});

describe("generate_image_to_3d backend configuration", () => {
  afterAll(() => rmSync(work, { recursive: true, force: true }));

  it.each([
    ["meshy", "BACKEND_NOT_CONFIGURED"],
    ["rodin", "BACKEND_NOT_IMPLEMENTED"],
  ])("reports configuration errors for %s", async (backend, errorCode) => {
    await startWithBackend(backend);
    try {
      expect(await blenderPost(route, { imagePath })).toMatchObject({ ok: false, errorCode });
    } finally {
      await stopBlender();
    }
  });
});
