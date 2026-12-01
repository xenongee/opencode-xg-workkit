import assert from "node:assert/strict"
import test from "node:test"
import { convertCostJsonStream, convertCostPayload, convertCostStream } from "../models.ts"

const RATE = 83.9153

function collect(stream) {
    return new Response(stream).text()
}

function chunked(text, sizes) {
    const bytes = new TextEncoder().encode(text)
    const out = []
    let offset = 0
    let index = 0
    while (offset < bytes.length) {
        const size = sizes[index % sizes.length]
        out.push(bytes.slice(offset, offset + size))
        offset += size
        index += 1
    }
    return out
}

function streamOf(chunks) {
    return new ReadableStream({
        start(controller) {
            for (const chunk of chunks) controller.enqueue(chunk)
            controller.close()
        },
    })
}

function sse(event) {
    return `data: ${JSON.stringify(event)}\n\n`
}

function streaming(events, done = true) {
    return events.map(sse).join("") + (done ? "data: [DONE]\n\n" : "")
}

const withCost = (cost, extra = {}) => ({
    id: "c1", object: "chat.completion.chunk", created: 1, model: "m",
    choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
    usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15, cost, ...extra },
})

test("plain JSON body converts usage.cost from RUB to USD", async () => {
    const body = JSON.stringify({ id: "c1", usage: { prompt_tokens: 10, cost: 1000 } })
    const text = await collect(convertCostJsonStream(streamOf(chunked(body, [7, 3])), () => RATE))
    const payload = JSON.parse(text)
    assert.equal(payload.usage.cost.toFixed(6), (1000 / RATE).toFixed(6))
    assert.equal(payload.usage.prompt_tokens, 10, "other usage fields stay untouched")
})

test("plain JSON body converts numeric cost_details and drops an empty one", async () => {
    const body = JSON.stringify({ usage: { cost: 84, cost_details: { upsteam: 84, tax: 0 } } })
    const text = await collect(convertCostJsonStream(streamOf([new TextEncoder().encode(body)]), () => RATE))
    const details = JSON.parse(text).usage.cost_details
    assert.equal(details.upsteam.toFixed(6), (84 / RATE).toFixed(6))
    assert.equal(details.tax, 0)
})

test("SSE stream converts cost across a chunk split mid-data line", async () => {
    const text = streaming([withCost(1504)])
    // Split at an arbitrary byte offset, breaking the `data:` line in half.
    const chunks = chunked(text, [37])
    const output = await collect(convertCostStream(streamOf(chunks), () => RATE))
    const lines = output.split("\n").filter(line => line.startsWith("data: ") && !line.includes("[DONE]"))
    assert.equal(lines.length, 1)
    const payload = JSON.parse(lines[0].slice(6))
    assert.equal(payload.usage.cost.toFixed(6), (1504 / RATE).toFixed(6))
    assert.ok(output.trimEnd().endsWith("data: [DONE]"), "[DONE] terminator survives")
})

test("SSE without a rate drops usage.cost and keeps the stream intact", async () => {
    const text = streaming([withCost(1504, { cost_details: { upstream: 1504 } })])
    const output = await collect(convertCostStream(streamOf(chunked(text, [11, 5])), () => undefined))
    const lines = output.split("\n").filter(line => line.startsWith("data: {"))
    const payload = JSON.parse(lines[0].slice(6))
    assert.equal("cost" in payload.usage, false)
    assert.equal("cost_details" in payload.usage, false)
    assert.equal(payload.usage.total_tokens, 15)
    assert.ok(output.trimEnd().endsWith("data: [DONE]"))
})

test("SSE events without usage pass through byte for byte", async () => {
    const events = [
        { id: "c1", choices: [{ index: 0, delta: { content: "hello" } }] },
        { id: "c1", choices: [{ index: 0, delta: { content: " world" } }] },
    ]
    const text = streaming(events)
    const output = await collect(convertCostStream(streamOf(chunked(text, [9])), () => RATE))
    assert.equal(output, text)
})

test("non-JSON data and [DONE] are never rewritten", async () => {
    const text = "data: [DONE]\n\ndata: not-json\n\nevent: ping\ndata: {oops}\n\n"
    const output = await collect(convertCostStream(streamOf(chunked(text, [4])), () => RATE))
    assert.equal(output, text)
    assert.equal(convertCostPayload("not-json", RATE), undefined)
    assert.equal(convertCostPayload("[DONE]", RATE), undefined)
})

test("a payload without usage is left untouched", () => {
    assert.equal(convertCostPayload(JSON.stringify({ id: "x", choices: [] }), RATE), undefined)
    assert.equal(convertCostPayload(JSON.stringify({ usage: { prompt_tokens: 1 } }), RATE), undefined)
    assert.equal(convertCostPayload(JSON.stringify(["not", "an", "object"]), RATE), undefined)
})

test("JSON body without a convertible cost is returned unchanged", async () => {
    const body = JSON.stringify({ usage: { prompt_tokens: 3 } })
    const text = await collect(convertCostJsonStream(streamOf(chunked(body, [4])), () => RATE))
    assert.equal(text, body)
})

test("a zero rate is treated as no rate", () => {
    const payload = JSON.parse(convertCostPayload(JSON.stringify(withCost(84)), 0))
    assert.equal("cost" in payload.usage, false)
    const negative = JSON.parse(convertCostPayload(JSON.stringify(withCost(84)), -1))
    assert.equal("cost" in negative.usage, false)
})

test("SSE splitting does not merge or lose events", async () => {
    const events = [withCost(100), { id: "c2", choices: [{ index: 0, delta: { content: "x" } }] }, withCost(200)]
    const text = streaming(events, false)
    const output = await collect(convertCostStream(streamOf(chunked(text, [1])), () => RATE))
    assert.equal(output.split("data: ").length - 1, 3, "one data line per event")
    const costs = output.split("\n")
        .filter(line => line.startsWith("data: {"))
        .map(line => JSON.parse(line.slice(6)).usage?.cost)
        .filter(cost => cost !== undefined)
    assert.deepEqual(costs.map(c => c.toFixed(4)), [(100 / RATE).toFixed(4), (200 / RATE).toFixed(4)])
})

test("SSE with CRLF line endings preserves \\r\\n when rewriting cost", async () => {
    const text = `data: ${JSON.stringify(withCost(84))}\r\n\r\ndata: [DONE]\r\n\r\n`
    const output = await collect(convertCostStream(streamOf(chunked(text, [13])), () => RATE))
    assert.ok(output.includes("\r\n\r\ndata: [DONE]\r\n\r\n"))
    const line = output.split("\r\n").find(part => part.startsWith("data: {"))
    assert.ok(line)
    assert.equal(JSON.parse(line.slice(6)).usage.cost.toFixed(6), (84 / RATE).toFixed(6))
})
