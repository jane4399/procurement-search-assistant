import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import vm from "node:vm";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const load = createRequire(import.meta.url);
function renderFile(file, name, props) {
  const module = {exports:{}};
  const code = ts.transpileModule(readFileSync(new URL("../app/" + file, import.meta.url),"utf8"), {
    compilerOptions: {module:ts.ModuleKind.CommonJS, jsx:ts.JsxEmit.ReactJSX, target:ts.ScriptTarget.ES2022},
  }).outputText;
  vm.runInNewContext(code + "\nexports.component = " + name, {
    module, exports:module.exports,
    require: id => id === "./workspace" ? {Icon:() => null} : id.startsWith(".") ? {} : load(id),
  });
  return renderToStaticMarkup(React.createElement(module.exports.component, props));
}

test("the schedule leads with impact, then late suppliers, then source details", () => {
  const call = {name:"Demo",date_kind:"DATE",id:"v",snapshot_id:"1",source_sheet:"Ships",source_row:8,destination:"Port"};
  const html = renderFile("vessel-watch.tsx", "VesselWatch", {
    dueDate:"2027-01-05", watch:{status:"changed",version:1,manualDueDate:"",candidates:[],
      confirmed:{...call,schedule_date:"2027-01-05"},proposed:{...call,schedule_date:"2027-01-02"},
      impacts:[
        {vendorId:"a",name:"Same day",arrival:"2027-01-02",before:"green",after:"yellow"},
        {vendorId:"b",name:"Late supplier",arrival:"2027-01-04",before:"green",after:"red"},
      ]},
  });
  assert.match(html,/Delivery moved 3 days earlier/);
  assert.match(html,/Late supplier.*2 days late.*Same day.*On cutoff.*<details>.*DATE \/ DELIVERY DATE.*Row 8/s);
  assert.doesNotMatch(html,/The schedule date changed|<details open/);
});

test("quote presentation compares full packs, not the requested quantity times unit price", () => {
  const html = renderFile("page.tsx", "VendorResultCard", {
    unit:"EA", index:0, vendor:{name:"Demo",score:76,registered:true,matchFacts:{exact:2,bought:1,quoted:1},
      reasons:["Calculation detail"], relevantOutcomes:[], lastKnownLead:1,lastKnownPrice:24,
      priceEvidence:{pack_unit:"EA/CS",currency:"USD"},quote:{unitPrice:1,total:264,packSize:24,packs:11,received:264,extra:14,currency:"USD"}},
  });
  assert.match(html,/2 exact matches · 1 related purchase · 1 related quote/);
  assert.match(html,/\$264\.00.*11 × 24 EA.*264 EA · 14 extra.*1 day<.*Delivery.*Unknown.*<details.*Calculation detail/s);
  assert.doesNotMatch(html,/1 days|Record result/);
});

test("cold-start vendors beyond the former 14-row limit remain visible, without inventing a success rate", () => {
  const vendors = Array.from({length:16}, (_,i)=>({id:String(i),name:"Vendor "+i,orderCount:16-i,categories:["Steel"]}));
  const html = renderFile("page.tsx", "CategoryMatrix", {vendors, outcomes:[]});
  assert.match(html,/Vendor 15/);
  assert.match(html,/>Steel</);
  assert.doesNotMatch(html,/>0%/);
});
