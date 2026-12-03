"""Self-contained HTML/CSS/JS configuration UI for the Wave Overhangs plugin.

Renders inside OrcaSlicer's Plugins Config dialog (``has_config_ui`` /
``get_config_ui``), using only the injected ``window.orca`` bridge and
``--orca-*`` CSS theme variables so it follows OrcaSlicer's light/dark theme.
"""

from __future__ import annotations

import json

from .config import WaveOverhangConfig

_CONFIG_UI_TEMPLATE = r"""
<style>
  :root {
    --ink:      var(--orca-fg, #1f2429);
    --paper:    var(--orca-bg, #ffffff);
    --surface:  var(--orca-bg-alt, rgba(127, 127, 127, 0.06));
    --rule:     var(--orca-border, #d9dee3);
    --quiet:    var(--orca-muted, #6b7580);
    --live:     var(--orca-accent, #009688);
    --live-ink: var(--orca-accent-fg, #ffffff);
    --ui:       var(--orca-font, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif);
    --mono:     ui-monospace, "Cascadia Mono", "SF Mono", Menlo, Consolas, monospace;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --ink:     var(--orca-fg, #e4e6e8);
      --paper:   var(--orca-bg, #2b2d30);
      --surface: var(--orca-bg-alt, rgba(255, 255, 255, 0.04));
      --rule:    var(--orca-border, #3d4043);
      --quiet:   var(--orca-muted, #9aa0a6);
    }
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0;
    background: var(--paper);
    color: var(--ink);
    font: 13px/1.45 var(--ui);
  }
  .panel { display: flex; flex-direction: column; height: 100%; }
  .head {
    display: flex; align-items: center; gap: 10px;
    padding: 10px 16px;
    border-bottom: 1px solid var(--rule);
  }
  .mark {
    font: 600 11px/1 var(--mono); letter-spacing: .12em; text-transform: uppercase;
    color: var(--live);
  }
  .head-note { font-size: 11px; color: var(--quiet); flex: 1; }
  .toggle-pill {
    display: inline-flex; align-items: center; gap: 6px;
    font-size: 12px; cursor: pointer; user-select: none;
  }
  .body {
    flex: 1; min-height: 0; overflow: auto;
    padding: 12px 16px 18px;
    display: flex; flex-direction: column; gap: 12px;
  }
  .preview-card {
    display: grid; grid-template-columns: 168px minmax(0, 1fr); gap: 14px;
    align-items: center;
    border: 1px solid var(--rule); border-radius: 8px;
    padding: 10px 12px; background: var(--surface);
  }
  @media (max-width: 460px) {
    .preview-card { grid-template-columns: 1fr; }
  }
  .preview-card svg { width: 100%; height: auto; display: block; }
  .preview-meta { font-size: 11.5px; color: var(--quiet); }
  .preview-meta b { color: var(--ink); font-family: var(--mono); }
  .preview-meta .hint { margin-top: 6px; font-size: 11px; }

  .svg-base { fill: var(--rule); opacity: 0.45; }
  .svg-oh   { fill: none; stroke: var(--rule); stroke-width: 1.2; stroke-dasharray: 3 2; }
  .svg-wall { fill: none; stroke: var(--ink); stroke-width: 1.4; opacity: 0.75; }
  .svg-wave { fill: none; stroke: var(--live); stroke-width: 1.3; stroke-linecap: round; }
  .svg-sub  { fill: none; stroke: var(--live); stroke-width: 0.9; stroke-opacity: 0.55; stroke-dasharray: 2 2; }
  .svg-lbl  { fill: var(--quiet); font: 8px var(--mono); }

  details.group {
    border: 1px solid var(--rule); border-radius: 8px;
    overflow: hidden;
  }
  details.group > summary {
    padding: 8px 12px; cursor: pointer; user-select: none;
    font: 600 11px/1.2 var(--mono); letter-spacing: .09em; text-transform: uppercase;
    color: var(--quiet); background: var(--surface);
    list-style: none; display: flex; align-items: center; justify-content: space-between;
  }
  details.group > summary::after { content: "▸"; font-size: 11px; }
  details.group[open] > summary::after { content: "▾"; }
  .fields { padding: 8px 12px 10px; display: flex; flex-direction: column; gap: 8px; }
  .frow {
    display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 6px 12px;
    align-items: center;
  }
  .frow.disabled { opacity: 0.45; }
  .flabel { font-size: 12.5px; color: var(--ink); }
  .fdesc  { grid-column: 1 / -1; font-size: 11px; color: var(--quiet); margin-top: -4px; }
  .fctrl  { display: flex; align-items: center; gap: 5px; }
  .fctrl input[type="number"], .fctrl select {
    font: 12px/1.2 var(--mono); color: var(--ink); background: var(--paper);
    border: 1px solid var(--rule); border-radius: 5px; padding: 4px 7px;
  }
  .fctrl input[type="number"] { width: 84px; text-align: right; }
  .fctrl select { min-width: 112px; }
  .fctrl input[type="checkbox"] { accent-color: var(--live); width: 15px; height: 15px; cursor: pointer; }
  .unit { font: 10.5px/1 var(--mono); color: var(--quiet); min-width: 34px; }

  .foot {
    display: flex; align-items: center; gap: 10px;
    padding: 10px 16px; border-top: 1px solid var(--rule);
  }
  .state { flex: 1; font-size: 11.5px; color: var(--quiet); }
  .state.dirty { color: var(--ink); font-weight: 600; }
  button {
    font: 12px/1 var(--ui); padding: 6px 14px; border-radius: 5px; cursor: pointer;
    border: 1px solid var(--rule); background: transparent; color: var(--ink);
  }
  button.go { border-color: var(--live); background: var(--live); color: var(--live-ink); }
  button:disabled { opacity: .45; cursor: default; }
  :focus-visible { outline: 2px solid var(--live); outline-offset: 1px; }
</style>

<div class="panel">
  <header class="head">
    <span class="mark">Wave Overhangs</span>
    <span class="head-note">Support-free cantilever wavefronts (OrcaSlicer 2.5+ plugin)</span>
    <label class="toggle-pill">
      <input type="checkbox" id="f-wave_overhangs">
      <span>Enabled</span>
    </label>
  </header>

  <div class="body">
    <div class="preview-card">
      <svg id="previewSvg" viewBox="0 0 180 105" aria-hidden="true"></svg>
      <div class="preview-meta">
        <div id="summaryLine"></div>
        <div class="hint" id="hintLine">Tip: On non-Bambu printers (Klipper/Marlin/Elegoo), OrcaSlicer only runs G-code post-processing on Export / Print — export .gcode and open it to preview the wave rings. Use Outer Perimeters = 0 for narrow tabs/rings.</div>
      </div>
    </div>
    <div id="groups"></div>
  </div>

  <footer class="foot">
    <span class="state" id="state"></span>
    <button type="button" id="restore">Restore defaults</button>
    <button type="button" id="save" class="go">Save</button>
  </footer>
</div>

<script>
(function () {
  var DEFAULTS = __ORCA_DEFAULTS__;

  var GROUPS = [
    {
      title: "General & Detection",
      open: true,
      fields: [
        { key: "wave_overhangs_instead_of_bridges", label: "Use instead of bridges", type: "bool",
          hint: "Force waves even on bridgeable spans (e.g. inward rings or counterbore lips)." },
        { key: "wave_overhang_min_length", label: "Minimum overhang contour", type: "float", min: 0, max: 50, step: 0.5, unit: "mm",
          hint: "Skip overhang regions whose outer contour length is below this (0 = no limit)." },
        { key: "wave_overhang_max_iterations", label: "Max wavefront iterations", type: "int", min: 0, max: 500, step: 1, unit: "rings",
          hint: "Safety cap on wavefronts per overhang region (0 = unlimited)." }
      ]
    },
    {
      title: "Pattern & Geometry",
      open: true,
      fields: [
        { key: "wave_overhang_pattern", label: "Wave pattern", type: "select",
          options: [["smart", "Smart"], ["monotonic", "Monotonic"], ["zigzag", "ZigZag"]],
          hint: "Smart starts each wave from the best-supported end; ZigZag chains back-and-forth; Monotonic prints uniformly." },
        { key: "wave_overhang_outer_perimeters", label: "Preserved outer walls", type: "int", min: 0, max: 20, step: 1, unit: "walls",
          hint: "Number of outermost normal perimeters kept intact in the overhang zone; inner walls become wave." },
        { key: "wave_overhang_line_spacing", label: "Wave line spacing", type: "float", min: 0.05, max: 2.0, step: 0.01, unit: "mm",
          hint: "Center-to-center spacing between adjacent wavefront rings (0.35 mm default for 0.4 mm nozzle)." },
        { key: "wave_overhang_flow_mm3_per_mm", label: "Wave extrusion flow", type: "float", min: 0.02, max: 1.5, step: 0.01, unit: "mm³/mm",
          hint: "Absolute plastic volume per mm of wave path (0.15 for 0.4 mm nozzle; scale by (nozzle/0.4)²)." },
        { key: "wave_overhang_perimeter_overlap", label: "Perimeter overlap", type: "float", min: 0, max: 5, step: 0.05, unit: "mm",
          hint: "Extends the wave boundary toward kept perimeters so the outermost ring bonds cleanly." },
        { key: "wave_overhang_minimum_width", label: "Minimum neck width", type: "float", min: 0, max: 20, step: 0.1, unit: "mm",
          hint: "Split overhang regions at narrow necks thinner than this (0 = disable splitting)." },
        { key: "wave_overhang_min_new_area", label: "Min area growth stop", type: "float", min: 0, max: 10, step: 0.005, unit: "mm²",
          hint: "Stop propagating when a wavefront adds less than this new area." }
      ]
    },
    {
      title: "Corner Reinforcement",
      open: false,
      fields: [
        { key: "wave_overhang_corner_taper_enable", label: "Enable corner reinforcement", type: "bool",
          hint: "Insert denser intercalated wavefronts near sharp convex overhang corners to reduce curling." },
        { key: "wave_overhang_line_spacing_corner", label: "Corner line spacing", type: "float", min: 0.05, max: 2.0, step: 0.01, unit: "mm",
          dependsOn: "wave_overhang_corner_taper_enable",
          hint: "Tighter wave spacing inside corner zones (must be smaller than main wave spacing)." },
        { key: "wave_overhang_corner_taper_distance", label: "Corner radius", type: "float", min: 0, max: 20, step: 0.5, unit: "mm",
          dependsOn: "wave_overhang_corner_taper_enable",
          hint: "Influence radius around each detected sharp corner vertex." },
        { key: "wave_overhang_corner_angle_threshold", label: "Corner angle threshold", type: "float", min: 10, max: 179, step: 5, unit: "deg",
          dependsOn: "wave_overhang_corner_taper_enable",
          hint: "Convex vertices with interior angle below this trigger reinforcement." }
      ]
    },
    {
      title: "Motion",
      open: true,
      fields: [
        { key: "wave_overhang_print_speed", label: "Wave print speed", type: "float", min: 0.1, max: 100, step: 0.5, unit: "mm/s",
          hint: "Print speed for mid-air wave extrusions (1.5–2.5 mm/s recommended)." },
        { key: "wave_overhang_perimeter_speed", label: "Wave-layer wall speed", type: "float", min: 0, max: 500, step: 1, unit: "mm/s",
          hint: "Wall speed on layers containing waves (0 = inherit normal wall speed)." },
        { key: "wave_overhang_travel_speed", label: "Wave travel speed", type: "float", min: 1, max: 500, step: 5, unit: "mm/s",
          hint: "Non-extruding hop speed between wave traces." },
        { key: "wave_overhang_end_retract_length", label: "End-of-wave retraction", type: "float", min: 0, max: 10, step: 0.1, unit: "mm",
          hint: "Forced retraction at the end of every wave line to prevent mid-air blobs (0 = normal retraction)." }
      ]
    },
    {
      title: "Cooling & Dwell",
      open: false,
      fields: [
        { key: "wave_overhang_fan_speed", label: "Part fan speed", type: "int", min: -1, max: 100, step: 5, unit: "%",
          hint: "Part cooling fan during waves (-1 = inherit, 100% recommended for PLA)." },
        { key: "wave_overhang_aux_fan_speed", label: "Aux fan speed", type: "int", min: -1, max: 100, step: 5, unit: "%",
          hint: "Auxiliary side fan during waves (-1 = inherit; requires printer auxiliary_fan enabled)." },
        { key: "wave_overhang_nozzle_temp", label: "Nozzle temp override", type: "int", min: 0, max: 350, step: 5, unit: "°C",
          hint: "Lower hotend temp during waves via M104 (0 = keep filament default; try 5–15 °C cooler)." },
        { key: "wave_overhang_min_wave_time", label: "Min time per wave line", type: "float", min: 0, max: 60, step: 0.5, unit: "s",
          hint: "Pad short wave paths with G4 dwell so rings freeze before the next pass." },
        { key: "wave_overhang_min_layer_time", label: "Min wave layer time", type: "float", min: 0, max: 300, step: 1, unit: "s",
          hint: "Pad wave layers with G4 dwell before the next layer lands." }
      ]
    },
    {
      title: "Floor Layers (Above Wave)",
      open: false,
      fields: [
        { key: "wave_overhang_floor_layers", label: "Solid floor layers", type: "int", min: 0, max: 20, step: 1, unit: "layers",
          hint: "Authoritative count of solid infill layers directly above each wave footprint." },
        { key: "wave_overhang_floor_use_hilbert", label: "Use Hilbert-curve floor", type: "bool",
          hint: "Replace solid floor infill above waves with low-stress fractal Hilbert paths." },
        { key: "wave_overhang_floor_hilbert_layers", label: "Hilbert layer count", type: "int", min: 0, max: 20, step: 1, unit: "layers",
          dependsOn: "wave_overhang_floor_use_hilbert",
          hint: "Apply Hilbert pattern only to the bottom M floor layers (0 = all floor layers)." },
        { key: "wave_overhang_floor_hilbert_density", label: "Hilbert floor density", type: "int", min: 1, max: 100, step: 5, unit: "%",
          dependsOn: "wave_overhang_floor_use_hilbert",
          hint: "100% = solid Hilbert floor." },
        { key: "wave_overhang_floor_print_speed", label: "Hilbert floor speed", type: "float", min: 0, max: 500, step: 5, unit: "mm/s",
          dependsOn: "wave_overhang_floor_use_hilbert",
          hint: "Print speed for Hilbert floor layers (0 = inherit solid infill speed)." },
        { key: "wave_overhang_floor_perimeter_speed", label: "Floor-layer wall speed", type: "float", min: 0, max: 500, step: 5, unit: "mm/s",
          hint: "Wall speed on floor layers above waves (0 = inherit normal wall speed)." },
        { key: "wave_overhang_floor_speed_ramp", label: "Floor speed ramp", type: "int", min: 0, max: 64, step: 1, unit: "layers",
          hint: "Linearly ramp floor speeds back to normal over this many layers (0 = step)." },
        { key: "wave_overhang_floor_fan_speed", label: "Hilbert floor fan", type: "int", min: -1, max: 100, step: 5, unit: "%",
          dependsOn: "wave_overhang_floor_use_hilbert",
          hint: "Part cooling fan during Hilbert floor (-1 = inherit; lower fan helps relax stress)." },
        { key: "wave_overhang_floor_aux_fan_speed", label: "Hilbert floor aux fan", type: "int", min: -1, max: 100, step: 5, unit: "%",
          dependsOn: "wave_overhang_floor_use_hilbert",
          hint: "Auxiliary fan during Hilbert floor (-1 = inherit)." }
      ]
    },
    {
      title: "Debug & Diagnostics",
      open: false,
      fields: [
        { key: "wave_overhang_debug_gcode", label: "Emit WAVE_OVERHANG G-code markers", type: "bool",
          hint: "Writes ; WAVE_OVERHANG_BUILD / CONFIG / START / END comments (compatible with waveoverhangs.com)." }
      ]
    }
  ];

  var form = {};
  var stored = {};
  var context = (window.orca && window.orca.getContext) ? window.orca.getContext() : { scope: "global" };
  var savedTimer = 0;

  function coerce(key, val) {
    var def = DEFAULTS[key];
    if (typeof def === "boolean") return Boolean(val);
    if (typeof def === "string") return String(val == null ? def : val);
    var n = parseFloat(val);
    if (!isFinite(n)) return def;
    return Number.isInteger(def) && key.indexOf("speed") < 0 && key.indexOf("spacing") < 0 &&
           key.indexOf("overlap") < 0 && key.indexOf("width") < 0 && key.indexOf("area") < 0 &&
           key.indexOf("flow") < 0 && key.indexOf("distance") < 0 && key.indexOf("angle") < 0 &&
           key.indexOf("length") < 0 && key.indexOf("time") < 0 && key.indexOf("retract") < 0
      ? Math.round(n) : n;
  }

  function merged(cfg) {
    var out = {};
    Object.keys(DEFAULTS).forEach(function (k) {
      out[k] = (cfg && cfg[k] !== undefined) ? coerce(k, cfg[k]) : DEFAULTS[k];
    });
    return out;
  }

  function isDirty() {
    return Object.keys(DEFAULTS).some(function (k) { return form[k] !== stored[k]; });
  }

  function drawPreview() {
    var svg = [];
    // Supported base on left (x: 12..54, y: 16..88), cantilever extending right (x: 54..166, y: 16..88)
    svg.push('<rect class="svg-base" x="12" y="16" width="42" height="72" rx="2"/>');
    svg.push('<rect class="svg-oh" x="54" y="16" width="112" height="72" rx="2"/>');
    svg.push('<text class="svg-lbl" x="33" y="99" text-anchor="middle">SUPPORTED</text>');
    svg.push('<text class="svg-lbl" x="110" y="99" text-anchor="middle">OVERHANG WAVEFRONTS</text>');

    var outerN = Math.max(0, Math.min(4, parseInt(form.wave_overhang_outer_perimeters, 10) || 0));
    for (var w = 0; w < outerN; w++) {
      var pad = 2 + w * 3.5;
      svg.push('<rect class="svg-wall" x="' + (12 + pad) + '" y="' + (16 + pad) +
        '" width="' + (154 - 2 * pad) + '" height="' + (72 - 2 * pad) + '" rx="1.5"/>');
    }

    var sp = Math.max(0.15, Math.min(1.0, parseFloat(form.wave_overhang_line_spacing) || 0.35));
    var pxStep = Math.max(5.5, Math.min(18, sp * 28));
    var insetY = 18 + outerN * 3.5;
    var maxX = 164 - outerN * 3.5;
    var yMid = 52;
    var h = (88 - outerN * 3.5) - insetY;

    if (form.wave_overhangs) {
      var x = 56;
      var idx = 0;
      var taper = Boolean(form.wave_overhang_corner_taper_enable);
      while (x < maxX - 2 && idx < 22) {
        var bend = Math.min(10, (x - 52) * 0.14);
        var d = "M " + x.toFixed(1) + " " + insetY.toFixed(1) +
                " Q " + (x + bend).toFixed(1) + " " + yMid.toFixed(1) +
                " " + x.toFixed(1) + " " + (insetY + h).toFixed(1);
        svg.push('<path class="svg-wave" d="' + d + '"/>');
        if (taper && x > maxX - 38) {
          var sx = x + pxStep * 0.5;
          if (sx < maxX - 2) {
            svg.push('<path class="svg-sub" d="M ' + sx.toFixed(1) + ' ' + insetY.toFixed(1) +
                     ' L ' + sx.toFixed(1) + ' ' + (insetY + 14).toFixed(1) + '"/>');
            svg.push('<path class="svg-sub" d="M ' + sx.toFixed(1) + ' ' + (insetY + h - 14).toFixed(1) +
                     ' L ' + sx.toFixed(1) + ' ' + (insetY + h).toFixed(1) + '"/>');
          }
        }
        x += pxStep;
        idx++;
      }
    }

    document.getElementById("previewSvg").innerHTML = svg.join("");
    var summary = form.wave_overhangs
      ? "Pattern: <b>" + form.wave_overhang_pattern + "</b> · Spacing: <b>" +
        Number(form.wave_overhang_line_spacing).toFixed(2) + " mm</b> · Flow: <b>" +
        Number(form.wave_overhang_flow_mm3_per_mm).toFixed(2) + " mm³/mm</b> · Speed: <b>" +
        Number(form.wave_overhang_print_speed).toFixed(1) + " mm/s</b> · Floors: <b>" +
        form.wave_overhang_floor_layers + (form.wave_overhang_floor_use_hilbert ? " (Hilbert)" : "") + "</b>"
      : "Wave Overhangs is currently <b>disabled</b> (pass-through).";
    document.getElementById("summaryLine").innerHTML = summary;
  }

  function refreshState() {
    var dirty = isDirty();
    document.getElementById("save").disabled = context.readOnly || !dirty;
    if (savedTimer) return;
    var el = document.getElementById("state");
    el.textContent = context.readOnly ? "Read-only configuration" : (dirty ? "Unsaved changes" : "");
    el.classList.toggle("dirty", dirty && !context.readOnly);
  }

  function refreshDependencies() {
    GROUPS.forEach(function (g) {
      g.fields.forEach(function (f) {
        var row = document.getElementById("row-" + f.key);
        var input = document.getElementById("f-" + f.key);
        var depOff = f.dependsOn && !form[f.dependsOn];
        var off = context.readOnly || !form.wave_overhangs || depOff;
        if (row) row.classList.toggle("disabled", !form.wave_overhangs || depOff);
        if (input) input.disabled = off;
      });
    });
    document.getElementById("f-wave_overhangs").disabled = Boolean(context.readOnly);
  }

  function labelRestore() {
    var btn = document.getElementById("restore");
    var preset = context.scope === "preset";
    btn.textContent = preset ? "Use global settings" : "Restore defaults";
    btn.disabled = context.readOnly || (preset && !context.hasPresetOverride);
  }

  function announce(msg) {
    var el = document.getElementById("state");
    el.textContent = msg;
    el.classList.remove("dirty");
    clearTimeout(savedTimer);
    savedTimer = setTimeout(function () { savedTimer = 0; refreshState(); }, 2200);
  }

  function buildUI() {
    var host = document.getElementById("groups");
    GROUPS.forEach(function (group) {
      var det = document.createElement("details");
      det.className = "group";
      if (group.open) det.open = true;
      var sum = document.createElement("summary");
      sum.textContent = group.title;
      det.appendChild(sum);

      var box = document.createElement("div");
      box.className = "fields";
      group.fields.forEach(function (f) {
        var row = document.createElement("div");
        row.className = "frow";
        row.id = "row-" + f.key;

        var lbl = document.createElement("label");
        lbl.className = "flabel";
        lbl.htmlFor = "f-" + f.key;
        lbl.textContent = f.label;
        row.appendChild(lbl);

        var ctrl = document.createElement("div");
        ctrl.className = "fctrl";
        var input;
        if (f.type === "bool") {
          input = document.createElement("input");
          input.type = "checkbox";
          input.addEventListener("change", function () {
            form[f.key] = input.checked;
            refreshDependencies(); drawPreview(); refreshState();
          });
        } else if (f.type === "select") {
          input = document.createElement("select");
          f.options.forEach(function (pair) {
            var opt = document.createElement("option");
            opt.value = pair[0];
            opt.textContent = pair[1];
            input.appendChild(opt);
          });
          input.addEventListener("change", function () {
            form[f.key] = input.value;
            drawPreview(); refreshState();
          });
        } else {
          input = document.createElement("input");
          input.type = "number";
          if (f.min !== undefined) input.min = String(f.min);
          if (f.max !== undefined) input.max = String(f.max);
          if (f.step !== undefined) input.step = String(f.step);
          input.addEventListener("input", function () {
            var v = parseFloat(input.value);
            if (isFinite(v)) {
              form[f.key] = f.type === "int" ? Math.round(v) : v;
              drawPreview(); refreshState();
            }
          });
          input.addEventListener("change", function () {
            var v = parseFloat(input.value);
            if (!isFinite(v)) v = DEFAULTS[f.key];
            if (f.min !== undefined) v = Math.max(f.min, v);
            if (f.max !== undefined) v = Math.min(f.max, v);
            form[f.key] = f.type === "int" ? Math.round(v) : v;
            input.value = String(form[f.key]);
            drawPreview(); refreshState();
          });
        }
        input.id = "f-" + f.key;
        ctrl.appendChild(input);
        if (f.unit) {
          var u = document.createElement("span");
          u.className = "unit";
          u.textContent = f.unit;
          ctrl.appendChild(u);
        }
        row.appendChild(ctrl);

        row.addEventListener("mouseenter", function () {
          document.getElementById("hintLine").textContent = f.hint || "";
        });
        input.addEventListener("focus", function () {
          document.getElementById("hintLine").textContent = f.hint || "";
        });
        box.appendChild(row);
      });
      det.appendChild(box);
      host.appendChild(det);
    });

    var master = document.getElementById("f-wave_overhangs");
    master.addEventListener("change", function () {
      form.wave_overhangs = master.checked;
      refreshDependencies(); drawPreview(); refreshState();
    });
  }

  function load(cfg) {
    stored = merged(cfg);
    form = merged(cfg);
    document.getElementById("f-wave_overhangs").checked = Boolean(form.wave_overhangs);
    GROUPS.forEach(function (g) {
      g.fields.forEach(function (f) {
        var el = document.getElementById("f-" + f.key);
        if (!el) return;
        if (f.type === "bool") el.checked = Boolean(form[f.key]);
        else el.value = String(form[f.key]);
      });
    });
    refreshDependencies();
    drawPreview();
    refreshState();
    labelRestore();
  }

  buildUI();
  load(window.orca ? window.orca.getConfig() : {});

  document.getElementById("save").addEventListener("click", function () {
    if (window.orca) window.orca.saveConfig(form);
  });
  document.getElementById("restore").addEventListener("click", function () {
    if (window.orca) window.orca.restoreDefaults();
  });
  if (window.orca && window.orca.onConfig) {
    var first = true;
    window.orca.onConfig(function (cfg) {
      if (first) { first = false; return; }
      if (window.orca.getContext) context = window.orca.getContext();
      load(cfg);
      announce("Saved");
    });
  }
})();
</script>
"""


def build_config_ui_html() -> str:
    """Return the self-contained HTML configuration UI populated with default values."""
    return _CONFIG_UI_TEMPLATE.replace("__ORCA_DEFAULTS__", json.dumps(WaveOverhangConfig.default_dict()))
