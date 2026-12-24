"use strict";
const $ = (id) => document.getElementById(id);
const show = (id, value) => {
  $(id).textContent = value;
};
let scanned = false, signature = "", busy = false;
const fields = new Map();
async function request(path, data) {
  const options = data
    ? {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Bridge": "1" },
      body: JSON.stringify(data),
    }
    : {};
  const response = await fetch("./" + path, { ...options, cache: "no-store" });
  if (!response.ok) throw new Error("Request failed");
  return response.json();
}
async function discover() {
  $("scan").disabled = true;
  $("choices").replaceChildren();
  show("notice", "Searching for Nanoleaf controllers…");
  try {
    const results = await request("discover", {});
    if ($("setup").hidden) return;
    show(
      "notice",
      results.length
        ? "Choose a controller below."
        : "No controllers found. You can enter the controller’s IP address.",
    );
    for (const { name, ip } of results) {
      const button = document.createElement("button");
      button.textContent = name + " · " + ip;
      button.onclick = () => {
        $("address").value = ip;
      };
      $("choices").append(button);
    }
    if (results.length === 1 && !$("address").value) {
      $("address").value = results[0].ip;
    }
  } catch {
    if (!$("setup").hidden) {
      show(
        "notice",
        "Discovery unavailable. Enter the controller’s IP address.",
      );
    }
  } finally {
    $("scan").disabled = false;
  }
}
$("scan").onclick = discover;
$("pair").onclick = async () => {
  $("pair").disabled = true;
  try {
    await request("pair", { ip: $("address").value.trim() });
    await refresh();
  } catch {
    show(
      "notice",
      "Pairing failed. Check the address and try again while the LED flashes.",
    );
  } finally {
    $("pair").disabled = false;
  }
};
async function change(key, value) {
  try {
    await request("control", { key, value });
    show("notice", value === "PRESS" ? "Request queued." : "Applying change…");
    setTimeout(refresh, 600);
  } catch {
    show(
      "notice",
      "Could not apply the change. Check the connection and try again.",
    );
  }
}
function build(controls) {
  fields.clear();
  for (const id of ["basic", "zones", "advanced", "actions"]) {
    $(id).replaceChildren();
  }
  for (const [key, [type, name, options]] of Object.entries(controls)) {
    if (type === "button") {
      const button = document.createElement("button");
      button.textContent = name;
      button.onclick = () => change(key, "PRESS");
      $("actions").append(button);
      continue;
    }
    const row = document.createElement("div"),
      input = document.createElement("input");
    const label = document.createElement("label"),
      output = document.createElement("output");
    input.id = "input-" + key;
    label.htmlFor = input.id;
    label.textContent = key.startsWith("scale_")
      ? name.replace(/ brightness multiplier$/, "")
      : name;
    row.className = "row";
    row.append(label, input);
    if (type === "switch") {
      input.type = "checkbox";
      input.onchange = () => change(key, input.checked ? "ON" : "OFF");
      $("advanced").append(row);
    } else {
      Object.assign(input, {
        type: "range",
        min: options.min,
        max: options.max,
        step: options.step,
      });
      input.oninput = () => {
        output.textContent = input.value +
          (options.unit_of_measurement === "%" ? "%" : " fps");
      };
      input.onchange = () => change(key, Number(input.value));
      row.append(output);
      $(key.startsWith("scale_") ? "zones" : "basic").append(row);
    }
    fields.set(key, input);
  }
  $("zoneSection").hidden = !$("zones").children.length;
}
async function refresh() {
  if (busy) return;
  busy = true;
  try {
    const data = await request("status");
    show("version", "v" + data.version);
    show(
      "subtitle",
      data.metrics ? data.ip + " · " + data.panels + " panels" : data.message,
    );
    $("setup").hidden = data.paired || data.manual;
    $("dashboard").hidden = !data.metrics;
    if (!data.paired && data.manual) {
      show("notice", "Enter the IP for your manual token in Configuration.");
      return;
    }
    if (!data.paired && !scanned) {
      scanned = true;
      if (data.ip) {
        $("address").value = data.ip;
        $("address").readOnly = true;
        $("scan").hidden = true;
      } else discover();
    }
    if (data.paired) show("notice", "");
    if (!data.metrics) return;
    const next = JSON.stringify(data.controls);
    if (signature !== next) {
      build(data.controls);
      signature = next;
    }
    for (const [key, input] of fields) {
      if (input.matches(":active")) continue;
      if (input.type === "checkbox") input.checked = data.values[key] === "ON";
      else {
        input.value = data.values[key];
        input.oninput();
      }
    }
    const m = data.metrics;
    show("mode", m.mode);
    show(
      "controller",
      m.controller === null
        ? "Checking"
        : m.controller === "ON"
        ? "Online"
        : "Offline",
    );
    show("mqtt", data.connected ? "Connected" : "Offline");
    $("metrics").replaceChildren();
    for (
      const [name, value] of Object.entries({
        "Actual stream rate": m.fps + " fps",
        "Incoming commands": m.commands + " /s",
        "Response time": m.latency == null ? "—" : m.latency + " ms",
        "Stream uptime": m.uptime + " s",
        "Recoveries": m.recoveries,
        "Last error": m.error,
      })
    ) {
      const dt = document.createElement("dt"),
        dd = document.createElement("dd");
      dt.textContent = name;
      dd.textContent = value;
      $("metrics").append(dt, dd);
    }
  } catch {
    show("notice", "Connection interrupted. Retrying…");
  } finally {
    busy = false;
  }
}
refresh();
setInterval(refresh, 5000);
