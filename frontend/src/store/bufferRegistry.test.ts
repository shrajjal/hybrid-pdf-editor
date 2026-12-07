import { beforeEach, describe, expect, it } from "vitest";
import { sid } from "../test/fixtures";
import { bufferRegistry } from "./bufferRegistry";

const A = sid("a");
const B = sid("b");
const C = sid("c");

describe("bufferRegistry", () => {
  beforeEach(() => bufferRegistry.clear());

  it("puts, gets, and drops buffers", () => {
    const bytes = new ArrayBuffer(8);
    bufferRegistry.put(A, bytes);
    expect(bufferRegistry.get(A)).toBe(bytes);
    expect(bufferRegistry.has(A)).toBe(true);
    expect(bufferRegistry.drop(A)).toBe(true);
    expect(bufferRegistry.get(A)).toBeUndefined();
    expect(bufferRegistry.drop(A)).toBe(false);
  });

  it("put replaces an existing buffer", () => {
    const first = new ArrayBuffer(1);
    const second = new ArrayBuffer(2);
    bufferRegistry.put(A, first);
    bufferRegistry.put(A, second);
    expect(bufferRegistry.get(A)).toBe(second);
    expect(bufferRegistry.ids()).toEqual([A]);
  });

  it("dropAllExcept keeps only the given ids and reports the rest", () => {
    for (const id of [A, B, C]) bufferRegistry.put(id, new ArrayBuffer(1));
    expect(bufferRegistry.dropAllExcept([B]).sort()).toEqual([A, C]);
    expect(bufferRegistry.ids()).toEqual([B]);
    expect(bufferRegistry.dropAllExcept(new Set([B]))).toEqual([]);
  });
});
