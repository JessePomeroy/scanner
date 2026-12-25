"""Runs the page's own script in Node with a small stand-in for the browser."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

PAGE = Path(__file__).resolve().parents[1] / "backend/app/web/index.html"

BROWSER = r"""
const assert = require("node:assert");
class Node {
  constructor(tag) { Object.assign(this, {tag, nodeType: 1, children: [], on: {}, style: {}, dataset: {}, hidden: false, parent: null}); }
  addEventListener(type, call) { (this.on[type] ??= []).push(call); }
  setAttribute(key, value) { this[key] = value === "" ? true : value; }
  append(child) { child.parent = this; this.children.push(child); }
  replaceChildren(...nodes) { this.children.forEach((child) => { child.parent = null; }); this.children = []; nodes.forEach((node) => node && this.append(node)); }
  fire(type, event = {}) { return Promise.all((this.on[type] || []).map((call) => call({preventDefault() {}, pointerId: 1, ...event}))); }
  getBoundingClientRect() { return {left: 0, top: 0, width: 100, height: 100}; }
  setPointerCapture() {}
  get isConnected() { return this === viewNode || Boolean(this.parent && this.parent.isConnected); }
}
const images = [];
class Picture extends Node {
  constructor() { super("img"); this.complete = true; images.push(this); }
  set src(value) { this.url = value; this.complete = value === ""; }
  get src() { return this.url; }
  get id() { return this.url && Number(/photos\/(\d+)/.exec(this.url)[1]); }
  settle(type) { this.complete = true; this.fire(type); if (this["on" + type]) this["on" + type](); }
}
const viewNode = new Node("div"), home = new Node("a");
globalThis.document = {
  getElementById: (id) => id === "view" ? viewNode : id === "home-link" ? home : null,
  createElement: (tag) => tag === "img" ? new Picture() : new Node(tag),
  createTextNode: (text) => ({nodeType: 3, text}),
  addEventListener() {},
};
globalThis.Image = Picture;
globalThis.window = {addEventListener() {}};
globalThis.location = {hash: "#/scan/job"};
globalThis.localStorage = {getItem: () => null, setItem() {}};
let timers = [], sent = [];
globalThis.setTimeout = (call, wait) => { timers.push({call, wait}); return timers.at(-1); };
globalThis.clearTimeout = (timer) => { timers = timers.filter((other) => other !== timer); };
globalThis.fetch = async (path, options) => {
  if (options) sent.push(JSON.parse(options.body));
  const body = path.endsWith("/photos") ? {photos: Array.from({length: COUNT}, (_, i) => ({frame_id: i + 1}))}
    : {scan_id: "job", status: "processing", stage: "awaiting_box"};
  return {ok: !options, status: options ? 500 : 200, json: async () => options ? {detail: "no"} : body};
};
const settled = () => new Promise((done) => setImmediate(done));
const find = (test, node = viewNode) => test(node) ? node : (node.children || []).map((child) => find(test, child)).find(Boolean);
const step = (label) => find((node) => node["aria-label"] === `${label} photo`).fire("click");
const loading = () => images.slice(1).filter((image) => !image.complete).map((image) => image.id);
const drawAndSend = async () => {
  const photo = find((node) => node.className === "photo");
  await photo.fire("pointerdown", {clientX: 10, clientY: 10});
  await photo.fire("pointermove", {clientX: 80, clientY: 80});
  await photo.fire("pointerup", {clientX: 80, clientY: 80});
  sent = [];
  const go = find((node) => node.className === "primary wide");
  if (!go.disabled) await go.fire("click");
  return sent.map((body) => body.frame_id);
};
"""


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class BoxPhotoTests(unittest.TestCase):
    def run_page(self, count: int, scenario: str) -> None:
        script = re.search(r"<script>(.*?)</script>", PAGE.read_text(), re.S).group(1)
        program = (f"const COUNT = {json.dumps(count)};\n{BROWSER}\n(() => {{{script}}})();\n"
                   f"(async () => {{ await settled(); await settled(); const shownPhoto = images[0];\n{scenario}\n}})()"
                   ".catch((error) => { console.error(error); process.exit(1); });")
        result = subprocess.run(["node", "-"], input=program, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_neighbours_are_fetched_only_after_the_photo_on_screen(self):
        self.run_page(36, """
          assert.deepEqual([shownPhoto.id, loading()], [1, []]);
          shownPhoto.settle("load");
          assert.deepEqual(loading(), [4]);
          images[1].settle("load");
          assert.deepEqual(loading(), [34]);
          images[2].settle("load");
          assert.deepEqual(loading(), []);
        """)

    def test_a_late_neighbour_never_changes_the_photo_a_box_is_sent_for(self):
        self.run_page(36, """
          shownPhoto.settle("load");
          assert.deepEqual(await drawAndSend(), [1]);
          await step("Next");
          await step("Next");
          assert.equal(shownPhoto.id, 7);
          assert.equal(images[1].src, "");             // the photo stepped past is given up
          images[1].settle("load");
          assert.deepEqual(loading(), []);
          assert.deepEqual(await drawAndSend(), []);   // photo 7 is not on screen yet
          shownPhoto.settle("load");
          assert.deepEqual(await drawAndSend(), [7]);
          images.at(-1).settle("load");
          assert.equal(shownPhoto.id, 7);
          assert.deepEqual(await drawAndSend(), [7]);
        """)

    def test_an_event_left_over_from_the_previous_photo_is_ignored(self):
        self.run_page(36, """
          await step("Next");
          await shownPhoto.fire("load");
          assert.deepEqual(await drawAndSend(), []);
        """)

    def test_a_failed_photo_is_loaded_again_until_the_screen_is_left(self):
        self.run_page(36, """
          const again = () => timers.filter((timer) => timer.wait === 2000);
          shownPhoto.settle("error");
          assert.equal(again().length, 1);
          again()[0].call();
          assert.deepEqual([shownPhoto.id, shownPhoto.complete], [1, false]);
          shownPhoto.settle("error");
          await step("Next");
          assert.equal(shownPhoto.id, 4);
          shownPhoto.settle("error");
          viewNode.replaceChildren();
          again().at(-1).call();
          assert.equal(shownPhoto.complete, true);     // nothing was requested
        """)

    def test_scans_with_one_two_or_three_photos_fetch_each_photo_once(self):
        for count in (1, 2, 3):
            with self.subTest(count=count):
                self.run_page(count, """
                  shownPhoto.settle("load");
                  while (loading().length) images.at(-1).settle("load");
                  assert.deepEqual(images.map((image) => image.id).sort(), Array.from({length: COUNT}, (_, i) => i + 1));
                """)


if __name__ == "__main__":
    unittest.main()
