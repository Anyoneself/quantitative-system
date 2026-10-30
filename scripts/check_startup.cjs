// Isolated Given/When/Then checks; never install tools or access a real VM.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawnSync } = require("node:child_process");

function mockTool() {
  const fs = require("node:fs");
  const path = require("node:path");
  const tool = path.basename(process.argv[2]);
  const args = process.argv.slice(3);
  const root = process.env.MOCK_ROOT;
  const wrapper = '#!/bin/sh\nexec "$MOCK_NODE" "$MOCK_SCRIPT" "$0" "$@"\n';
  fs.appendFileSync(path.join(root, "events"), JSON.stringify({
    tool, args, context: process.env.DOCKER_CONTEXT,
    image: process.env.QUANT_BASE_IMAGE,
    host: process.env.DOCKER_HOST,
  }) + "\n");
  if (tool === "uname") {
    console.log("Darwin");
  } else if (tool === "brew") {
    if (args[0] === "--prefix") {
      console.log(path.join(root, "formula"));
    } else {
      const formula = args[1];
      fs.writeFileSync(path.join(root, "bin", formula), wrapper, { mode: 0o755 });
      if (formula === "docker-buildx") {
        fs.mkdirSync(path.join(root, "formula", "bin"), { recursive: true });
        fs.writeFileSync(path.join(root, "formula", "bin", formula), wrapper, { mode: 0o755 });
      }
    }
  } else if (tool === "colima") {
    if (args.includes("status")) {
      process.exit(fs.existsSync(path.join(root, "running")) ? 0 : 1);
    }
    if (args[0] === "start") fs.writeFileSync(path.join(root, "running"), "");
  } else if (tool === "docker") {
    if (args[0] === "compose" && process.env.MOCK_STANDALONE === "1") process.exit(1);
    if (args[0] === "buildx" && process.env.MOCK_MISSING_BUILDX === "1") {
      process.exit(fs.existsSync(path.join(process.env.DOCKER_CONFIG, "cli-plugins", "docker-buildx")) ? 0 : 1);
    }
    if (args[0] === "info") {
      process.exit(fs.existsSync(path.join(root, "running")) && process.env.MOCK_NO_ENGINE !== "1" ? 0 : 1);
    }
    if (args[0] === "image") process.exit(1);
    if (args[0] === "pull") {
      process.exit((process.env.MOCK_FAILED_IMAGES || "").split(",").includes(args[1]) ? 1 : 0);
    }
  }
  if (tool === "docker" || tool === "docker-compose") {
    if (args.includes("up") && process.env.MOCK_UNHEALTHY === "1") process.exit(1);
    if (args.includes("build") && process.env.MOCK_BUILD_FAILURE === "1") process.exit(1);
  }
}

const project = path.resolve(__dirname, "..");
const temporary = fs.mkdtempSync(path.join(os.tmpdir(), "quant-startup-"));
let count = 0;

function fixture({ missing = [], extra = {}, config } = {}) {
  const root = fs.mkdtempSync(path.join(temporary, "case-"));
  fs.mkdirSync(path.join(root, "bin"));
  for (const name of ["start.sh", ".env.example", "docker-compose.yml", "Dockerfile"]) {
    fs.copyFileSync(path.join(project, name), path.join(root, name));
  }
  const mock = path.join(root, "mock.cjs");
  fs.writeFileSync(mock, `(${mockTool.toString()})();\n`);
  for (const name of ["colima", "docker", "docker-compose", "brew", "uname"]) {
    if (!missing.includes(name)) {
      fs.writeFileSync(path.join(root, "bin", name),
        '#!/bin/sh\nexec "$MOCK_NODE" "$MOCK_SCRIPT" "$0" "$@"\n', { mode: 0o755 });
    }
  }
  if (config !== undefined) fs.writeFileSync(path.join(root, ".env"), config);
  return {
    root,
    run(action = "start") {
      const events = path.join(root, "events");
      fs.writeFileSync(events, "");
      const result = spawnSync("/bin/bash", [path.join(root, "start.sh"), action], {
        encoding: "utf8",
        timeout: 15000,
        env: {
          PATH: `${path.join(root, "bin")}:/usr/bin:/bin`,
          HOME: root, DOCKER_CONFIG: path.join(root, ".docker"),
          MOCK_NODE: process.execPath, MOCK_SCRIPT: mock, MOCK_ROOT: root,
          DOCKER_HOST: "tcp://must-not-be-used:2375", ...extra,
        },
      });
      assert.ifError(result.error);
      result.events = fs.readFileSync(events, "utf8").trim().split("\n")
        .filter(Boolean).map(line => JSON.parse(line));
      return result;
    },
  };
}

function success(result) {
  assert.equal(result.status, 0, result.stdout + result.stderr);
}

try {
  // Given no .env / When starting / Then copy it and use Colima's Docker engine.
  const first = fixture();
  const started = first.run();
  success(started);
  assert.equal(fs.readFileSync(path.join(first.root, ".env"), "utf8"),
    fs.readFileSync(path.join(first.root, ".env.example"), "utf8"));
  assert.match(started.stdout, /Ready: http:\/\/127\.0\.0\.1:8000/);
  assert(started.events.some(e => e.tool === "colima" &&
    e.args.includes("docker") && e.args.includes("--activate=false")));
  assert(started.events.filter(e => e.tool === "docker").every(e =>
    e.context === "colima-quantitative-system" && e.host === undefined));
  count++;

  // Given existing CRLF config / When restarting / Then preserve it and reuse the VM.
  const custom = 'QUANT_WEB_PORT="8123"\r\nCOLIMA_PROFILE=default\r\nQUANT_AUTO_INSTALL=0';
  fs.writeFileSync(path.join(first.root, ".env"), custom);
  const restarted = first.run();
  success(restarted);
  assert.equal(fs.readFileSync(path.join(first.root, ".env"), "utf8"), custom);
  assert.match(restarted.stdout, /127\.0\.0\.1:8123/);
  assert(!restarted.events.some(e => e.tool === "colima" && e.args[0] === "start"));
  assert(restarted.events.filter(e => e.tool === "docker").every(e => e.context === "colima"));
  count++;

  // Given missing tools and failed primary image / When starting / Then install and fall back.
  const fallback = fixture({
    missing: ["colima", "docker"],
    config: 'QUANT_BASE_IMAGE=bad/python:3.11\nQUANT_BASE_IMAGE_FALLBACKS="good/python:3.11"\n',
    extra: { MOCK_FAILED_IMAGES: "bad/python:3.11", MOCK_STANDALONE: "1" },
  }).run();
  success(fallback);
  assert(fallback.events.some(e => e.tool === "brew" && e.args[1] === "colima"));
  assert(fallback.events.some(e => e.tool === "brew" && e.args[1] === "docker"));
  assert(fallback.events.some(e => e.tool === "docker-compose" && e.args.includes("up")));
  assert(fallback.events.some(e => e.args.includes("PYTHON_IMAGE=good/python:3.11")));
  count++;

  // Given no usable image / When starting / Then never build or start an old app.
  const noImage = fixture({ extra: { MOCK_FAILED_IMAGES: "python:3.11-slim" } }).run();
  assert.notEqual(noImage.status, 0);
  assert(!noImage.events.some(e => e.args.includes("build") || e.args.includes("up")));
  count++;

  // Given an unhealthy app / When waiting / Then show diagnostics, not success.
  const unhealthy = fixture({ extra: { MOCK_UNHEALTHY: "1" } }).run();
  assert.notEqual(unhealthy.status, 0);
  assert(!unhealthy.stdout.includes("Ready:"));
  assert(unhealthy.events.some(e => e.args.includes("logs")));
  assert(!unhealthy.events.some(e => e.args.includes("down")));
  count++;

  // Given shell syntax in .env / When parsing / Then never execute it.
  const unsafe = fixture();
  const marker = path.join(unsafe.root, "injected");
  fs.writeFileSync(path.join(unsafe.root, ".env"), `QUANT_WEB_PORT=$(touch ${marker})\n`);
  assert.notEqual(unsafe.run().status, 0);
  assert(!fs.existsSync(marker));
  count++;

  // Given running app / When inspecting or stopping / Then no installation or VM mutation.
  for (const action of ["status", "logs", "stop"]) {
    const result = first.run(action);
    success(result);
    assert(!result.events.some(e => e.tool === "brew" || e.args[0] === "start" || e.args.includes("down")));
  }
  count++;

  // Given build failure / When starting / Then do not start a stale image.
  const failedBuild = fixture({ extra: { MOCK_BUILD_FAILURE: "1" } }).run();
  assert.notEqual(failedBuild.status, 0);
  assert(!failedBuild.events.some(e => e.args.includes("up")));
  count++;

  // Given a running non-Docker profile / When starting / Then refuse without converting it.
  const wrongRuntime = fixture({ extra: { MOCK_NO_ENGINE: "1" } });
  fs.writeFileSync(path.join(wrongRuntime.root, "running"), "");
  const blocked = wrongRuntime.run();
  assert.notEqual(blocked.status, 0);
  assert(!blocked.events.some(e => e.args.includes("start") || e.args.includes("delete")));
  count++;

  // Given missing Buildx / When starting / Then install only its CLI plugin.
  const buildx = fixture({ extra: { MOCK_MISSING_BUILDX: "1" } }).run();
  success(buildx);
  assert(buildx.events.some(e => e.tool === "brew" && e.args[1] === "docker-buildx"));
  count++;

  // Given auto-install disabled / When a tool is absent / Then fail without installation.
  const disabled = fixture({ missing: ["colima"], config: "QUANT_AUTO_INSTALL=0\n" }).run();
  assert.notEqual(disabled.status, 0);
  assert(!disabled.events.some(e => e.tool === "brew"));
  count++;

  console.log(`Passed ${count} isolated startup scenarios (no real installs, VMs or containers).`);
} finally {
  fs.rmSync(temporary, { recursive: true, force: true });
}
