// @bun
// owner-helper.ts
import { open as open3, realpath } from "fs/promises";
import { createHash as createHash3 } from "crypto";
import path4 from "path";

// core/packages/core/src/session/acp/persistence.ts
import { mkdir as mkdir2, open as open2, readFile as readFile2, rename, unlink } from "fs/promises";
import path3 from "path";

// core/packages/util/src/flock.ts
import path from "path";
import os from "os";
import { randomBytes, randomUUID } from "crypto";
import { mkdir, readFile, rm, stat, utimes, writeFile } from "fs/promises";

// core/packages/util/src/hash.ts
import { createHash } from "crypto";
var Hash;
((Hash) => {
  function fast(input) {
    return createHash("sha1").update(input).digest("hex");
  }
  Hash.fast = fast;
  function sha256(input) {
    return createHash("sha256").update(input).digest("hex");
  }
  Hash.sha256 = sha256;
})(Hash ||= {});
// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Pipeable.js
var pipeArguments = (self, args) => {
  switch (args.length) {
    case 0:
      return self;
    case 1:
      return args[0](self);
    case 2:
      return args[1](args[0](self));
    case 3:
      return args[2](args[1](args[0](self)));
    case 4:
      return args[3](args[2](args[1](args[0](self))));
    case 5:
      return args[4](args[3](args[2](args[1](args[0](self)))));
    case 6:
      return args[5](args[4](args[3](args[2](args[1](args[0](self))))));
    case 7:
      return args[6](args[5](args[4](args[3](args[2](args[1](args[0](self)))))));
    case 8:
      return args[7](args[6](args[5](args[4](args[3](args[2](args[1](args[0](self))))))));
    case 9:
      return args[8](args[7](args[6](args[5](args[4](args[3](args[2](args[1](args[0](self)))))))));
    default: {
      let ret = self;
      for (let i = 0, len = args.length;i < len; i++) {
        ret = args[i](ret);
      }
      return ret;
    }
  }
};
var Prototype = {
  pipe() {
    return pipeArguments(this, arguments);
  }
};
var Class = /* @__PURE__ */ function() {
  function PipeableBase() {}
  PipeableBase.prototype = Prototype;
  return PipeableBase;
}();

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Function.js
var dual = function(arity, body) {
  if (typeof arity === "function") {
    return function() {
      return arity(arguments) ? body.apply(this, arguments) : (self) => body(self, ...arguments);
    };
  }
  switch (arity) {
    case 0:
    case 1:
      throw new RangeError(`Invalid arity ${arity}`);
    case 2:
      return function(a, b) {
        if (arguments.length >= 2) {
          return body(a, b);
        }
        return function(self) {
          return body(self, a);
        };
      };
    case 3:
      return function(a, b, c) {
        if (arguments.length >= 3) {
          return body(a, b, c);
        }
        return function(self) {
          return body(self, a, b);
        };
      };
    default:
      return function() {
        if (arguments.length >= arity) {
          return body.apply(this, arguments);
        }
        const args = arguments;
        return function(self) {
          return body(self, ...args);
        };
      };
  }
};
var identity = (a) => a;
var constant = (value) => () => value;
var constTrue = /* @__PURE__ */ constant(true);
var constFalse = /* @__PURE__ */ constant(false);
var constUndefined = /* @__PURE__ */ constant(undefined);
var constVoid = constUndefined;
function memoize(f) {
  const cache = new WeakMap;
  return (a) => {
    const cached = cache.get(a);
    if (cached !== undefined)
      return cached;
    const result = f(a);
    cache.set(a, result);
    return result;
  };
}
function memoizeIdempotent(f) {
  const cache = new WeakMap;
  return (a) => {
    const cached = cache.get(a);
    if (cached !== undefined)
      return cached;
    const result = f(a);
    cache.set(a, result);
    cache.set(result, result);
    return result;
  };
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/equal.js
var getAllObjectKeys = (obj) => {
  const keys = new Set(Reflect.ownKeys(obj));
  if (obj.constructor === Object)
    return keys;
  if (obj instanceof Error) {
    keys.delete("stack");
  }
  const proto = Object.getPrototypeOf(obj);
  let current = proto;
  while (current !== null && current !== Object.prototype) {
    const ownKeys = Reflect.ownKeys(current);
    for (let i = 0;i < ownKeys.length; i++) {
      keys.add(ownKeys[i]);
    }
    current = Object.getPrototypeOf(current);
  }
  if (keys.has("constructor") && typeof obj.constructor === "function" && proto === obj.constructor.prototype) {
    keys.delete("constructor");
  }
  return keys;
};
var byReferenceInstances = /* @__PURE__ */ new WeakSet;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Predicate.js
function isString(input) {
  return typeof input === "string";
}
function isNumber(input) {
  return typeof input === "number";
}
function isBoolean(input) {
  return typeof input === "boolean";
}
function isSymbol(input) {
  return typeof input === "symbol";
}
function isPropertyKey(u) {
  return isString(u) || isNumber(u) || isSymbol(u);
}
function isFunction(input) {
  return typeof input === "function";
}
function isNotUndefined(input) {
  return input !== undefined;
}
function isNotNullish(input) {
  return input != null;
}
function isUnknown(_) {
  return true;
}
function isObject(input) {
  return typeof input === "object" && input !== null && !Array.isArray(input);
}
function isObjectKeyword(input) {
  return typeof input === "object" && input !== null || isFunction(input);
}
var hasProperty = /* @__PURE__ */ dual(2, (self, property) => isObjectKeyword(self) && (property in self));
function isError(input) {
  return input instanceof Error;
}
function isIterable(input) {
  return hasProperty(input, Symbol.iterator) || isString(input);
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Hash.js
var symbol = "~effect/interfaces/Hash";
var hash = (self) => {
  switch (typeof self) {
    case "number":
      return number(self);
    case "bigint":
      return string(self.toString(10));
    case "boolean":
      return string(String(self));
    case "symbol":
      return string(String(self));
    case "string":
      return string(self);
    case "undefined":
      return string("undefined");
    case "function":
    case "object": {
      if (self === null) {
        return string("null");
      } else if (self instanceof Date) {
        if (Number.isNaN(self.getTime())) {
          return string("Invalid Date");
        }
        return string(self.toISOString());
      } else if (self instanceof RegExp) {
        return string(self.toString());
      } else {
        if (byReferenceInstances.has(self)) {
          return random(self);
        }
        if (hashCache.has(self)) {
          return hashCache.get(self);
        }
        const h = withVisitedTracking(self, () => {
          if (isHash(self)) {
            return self[symbol]();
          } else if (typeof self === "function") {
            return random(self);
          } else if (self instanceof DataView) {
            return array(new Uint8Array(self.buffer, self.byteOffset, self.byteLength));
          } else if (Array.isArray(self) || ArrayBuffer.isView(self)) {
            return array(self);
          } else if (self instanceof Map) {
            return hashMap(self);
          } else if (self instanceof Set) {
            return hashSet(self);
          }
          return structure(self);
        });
        hashCache.set(self, h);
        return h;
      }
    }
    default:
      throw new Error(`BUG: unhandled typeof ${typeof self} - please report an issue at https://github.com/Effect-TS/effect/issues`);
  }
};
var random = (self) => {
  if (!randomHashCache.has(self)) {
    randomHashCache.set(self, number(Math.floor(Math.random() * Number.MAX_SAFE_INTEGER)));
  }
  return randomHashCache.get(self);
};
var combine = /* @__PURE__ */ dual(2, (self, b) => self * 53 ^ b);
var optimize = (n) => n & 3221225471 | n >>> 1 & 1073741824;
var isHash = (u) => hasProperty(u, symbol);
var number = (n) => {
  if (n !== n) {
    return string("NaN");
  }
  if (n === Infinity) {
    return string("Infinity");
  }
  if (n === -Infinity) {
    return string("-Infinity");
  }
  let h = n | 0;
  if (h !== n) {
    h ^= n * 4294967295;
  }
  while (n > 4294967295) {
    h ^= n /= 4294967295;
  }
  return optimize(h);
};
var string = (str) => {
  let h = 5381, i = str.length;
  while (i) {
    h = h * 33 ^ str.charCodeAt(--i);
  }
  return optimize(h);
};
var structureKeys = (o, keys) => {
  let h = 12289;
  for (const key of keys) {
    h ^= combine(hash(key), hash(o[key]));
  }
  return optimize(h);
};
var structure = (o) => structureKeys(o, getAllObjectKeys(o));
var iterableWith = (seed, f) => (iter) => {
  let h = seed;
  for (const element of iter) {
    h ^= f(element);
  }
  return optimize(h);
};
var array = /* @__PURE__ */ iterableWith(6151, hash);
var hashMap = /* @__PURE__ */ iterableWith(/* @__PURE__ */ string("Map"), ([k, v]) => combine(hash(k), hash(v)));
var hashSet = /* @__PURE__ */ iterableWith(/* @__PURE__ */ string("Set"), hash);
var randomHashCache = /* @__PURE__ */ new WeakMap;
var hashCache = /* @__PURE__ */ new WeakMap;
var visitedObjects = /* @__PURE__ */ new WeakSet;
function withVisitedTracking(obj, fn) {
  if (visitedObjects.has(obj)) {
    return string("[Circular]");
  }
  visitedObjects.add(obj);
  const result = fn();
  visitedObjects.delete(obj);
  return result;
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Equal.js
var symbol2 = "~effect/interfaces/Equal";
function equals() {
  if (arguments.length === 1) {
    return (self) => compareBoth(self, arguments[0]);
  }
  return compareBoth(arguments[0], arguments[1]);
}
function compareBoth(self, that) {
  if (self === that)
    return true;
  if (self == null || that == null)
    return false;
  const selfType = typeof self;
  if (selfType !== typeof that) {
    return false;
  }
  if (selfType === "number" && self !== self && that !== that) {
    return true;
  }
  if (selfType !== "object" && selfType !== "function") {
    return false;
  }
  if (byReferenceInstances.has(self) || byReferenceInstances.has(that)) {
    return false;
  }
  return withCache(self, that, compareObjects);
}
function withVisitedTracking2(self, that, fn) {
  const hasLeft = visitedLeft.has(self);
  const hasRight = visitedRight.has(that);
  if (hasLeft && hasRight) {
    return true;
  }
  if (hasLeft || hasRight) {
    return false;
  }
  visitedLeft.add(self);
  visitedRight.add(that);
  const result = fn();
  visitedLeft.delete(self);
  visitedRight.delete(that);
  return result;
}
var visitedLeft = /* @__PURE__ */ new WeakSet;
var visitedRight = /* @__PURE__ */ new WeakSet;
function compareObjects(self, that) {
  if (hash(self) !== hash(that)) {
    return false;
  } else if (self instanceof Date) {
    if (!(that instanceof Date))
      return false;
    const selfTime = self.getTime();
    const thatTime = that.getTime();
    return selfTime === thatTime || Number.isNaN(selfTime) && Number.isNaN(thatTime);
  } else if (self instanceof RegExp) {
    if (!(that instanceof RegExp))
      return false;
    return self.toString() === that.toString();
  }
  const selfIsEqual = isEqual(self);
  const thatIsEqual = isEqual(that);
  if (selfIsEqual !== thatIsEqual)
    return false;
  const bothEquals = selfIsEqual && thatIsEqual;
  if (typeof self === "function" && !bothEquals) {
    return false;
  }
  return withVisitedTracking2(self, that, () => {
    if (bothEquals) {
      return self[symbol2](that);
    } else if (Array.isArray(self)) {
      if (!Array.isArray(that) || self.length !== that.length) {
        return false;
      }
      return compareArrays(self, that);
    } else if (ArrayBuffer.isView(self)) {
      const selfIsDataView = self instanceof DataView;
      if (!ArrayBuffer.isView(that) || self.byteLength !== that.byteLength || selfIsDataView !== that instanceof DataView) {
        return false;
      }
      if (selfIsDataView) {
        const thatDataView = that;
        return compareTypedArrays(new Uint8Array(self.buffer, self.byteOffset, self.byteLength), new Uint8Array(thatDataView.buffer, thatDataView.byteOffset, thatDataView.byteLength));
      }
      return compareTypedArrays(self, that);
    } else if (self instanceof Map) {
      if (!(that instanceof Map) || self.size !== that.size) {
        return false;
      }
      return compareMaps(self, that);
    } else if (self instanceof Set) {
      if (!(that instanceof Set) || self.size !== that.size) {
        return false;
      }
      return compareSets(self, that);
    }
    return compareRecords(self, that);
  });
}
function withCache(self, that, f) {
  let selfMap = equalityCache.get(self);
  if (!selfMap) {
    selfMap = new WeakMap;
    equalityCache.set(self, selfMap);
  } else if (selfMap.has(that)) {
    return selfMap.get(that);
  }
  const result = f(self, that);
  selfMap.set(that, result);
  let thatMap = equalityCache.get(that);
  if (!thatMap) {
    thatMap = new WeakMap;
    equalityCache.set(that, thatMap);
  }
  thatMap.set(self, result);
  return result;
}
var equalityCache = /* @__PURE__ */ new WeakMap;
function compareArrays(self, that) {
  for (let i = 0;i < self.length; i++) {
    if (!compareBoth(self[i], that[i])) {
      return false;
    }
  }
  return true;
}
function compareTypedArrays(self, that) {
  if (self.length !== that.length) {
    return false;
  }
  for (let i = 0;i < self.length; i++) {
    if (self[i] !== that[i]) {
      return false;
    }
  }
  return true;
}
function compareRecords(self, that) {
  const selfKeys = getAllObjectKeys(self);
  const thatKeys = getAllObjectKeys(that);
  if (selfKeys.size !== thatKeys.size) {
    return false;
  }
  for (const key of selfKeys) {
    if (!thatKeys.has(key) || !compareBoth(self[key], that[key])) {
      return false;
    }
  }
  return true;
}
function makeCompareMap(keyEquivalence, valueEquivalence) {
  return function compareMaps(self, that) {
    const thatEntries = Array.from(that);
    for (const [selfKey, selfValue] of self) {
      let found = false;
      for (let i = 0;i < thatEntries.length; i++) {
        const [thatKey, thatValue] = thatEntries[i];
        if (keyEquivalence(selfKey, thatKey) && valueEquivalence(selfValue, thatValue)) {
          thatEntries[i] = thatEntries[thatEntries.length - 1];
          thatEntries.pop();
          found = true;
          break;
        }
      }
      if (!found) {
        return false;
      }
    }
    return true;
  };
}
var compareMaps = /* @__PURE__ */ makeCompareMap(compareBoth, compareBoth);
function makeCompareSet(equivalence) {
  return function compareSets(self, that) {
    const thatValues = Array.from(that);
    for (const selfValue of self) {
      let found = false;
      for (let i = 0;i < thatValues.length; i++) {
        const thatValue = thatValues[i];
        if (equivalence(selfValue, thatValue)) {
          thatValues[i] = thatValues[thatValues.length - 1];
          thatValues.pop();
          found = true;
          break;
        }
      }
      if (!found) {
        return false;
      }
    }
    return true;
  };
}
var compareSets = /* @__PURE__ */ makeCompareSet(compareBoth);
var isEqual = (u) => hasProperty(u, symbol2);

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Redactable.js
var symbolRedactable = /* @__PURE__ */ Symbol.for("~effect/Redactable");
var isRedactable = (u) => hasProperty(u, symbolRedactable);
function redact(u) {
  if (isRedactable(u))
    return getRedacted(u);
  return u;
}
function getRedacted(redactable) {
  return redactable[symbolRedactable](globalThis[currentFiberTypeId]?.context ?? emptyContext);
}
var currentFiberTypeId = "~effect/Fiber/currentFiber";
var emptyMap = /* @__PURE__ */ new Map;
var emptyContext = {
  "~effect/Context": {},
  base: emptyMap,
  depth: 0,
  mapUnsafe: emptyMap,
  pipe() {
    return pipeArguments(this, arguments);
  }
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Formatter.js
function format(input, options) {
  const space = options?.space ?? 0;
  const ancestors = new WeakSet;
  const gap = !space ? "" : typeof space === "number" ? " ".repeat(space) : space;
  const ind = (d) => gap.repeat(d);
  const wrap = (v, body) => {
    const ctor = v?.constructor;
    return ctor && ctor !== Object.prototype.constructor && ctor.name ? `${ctor.name}(${body})` : body;
  };
  const ownKeys = (o) => {
    try {
      return Reflect.ownKeys(o);
    } catch {
      return ["[ownKeys threw]"];
    }
  };
  function recur(v, d = 0) {
    if (typeof v === "string")
      return JSON.stringify(v);
    if (typeof v === "number" || v == null || typeof v === "boolean" || typeof v === "symbol")
      return String(v);
    if (typeof v === "bigint")
      return String(v) + "n";
    if (typeof v === "object" || typeof v === "function") {
      if (ancestors.has(v))
        return CIRCULAR;
      ancestors.add(v);
      let output;
      if (symbolRedactable in v) {
        output = recur(getRedacted(v), d);
      } else if (Array.isArray(v)) {
        output = !gap || v.length <= 1 ? `[${v.map((x) => recur(x, d)).join(",")}]` : `[
${ind(d + 1)}${v.map((x) => recur(x, d + 1)).join(`,
` + ind(d + 1))}
${ind(d)}]`;
      } else if (v instanceof Date) {
        output = formatDate(v);
      } else if (!options?.ignoreToString && hasProperty(v, "toString") && typeof v["toString"] === "function" && v["toString"] !== Object.prototype.toString && v["toString"] !== Array.prototype.toString) {
        const s = safeToString(v);
        output = v instanceof Error && v.cause ? `${s} (cause: ${recur(v.cause, d)})` : s;
      } else if (Symbol.iterator in v) {
        output = `${v.constructor.name}(${recur(Array.from(v), d)})`;
      } else {
        const keys = ownKeys(v);
        if (!gap || keys.length <= 1) {
          const body = `{${keys.map((k) => `${formatPropertyKey(k)}:${recur(v[k], d)}`).join(",")}}`;
          output = wrap(v, body);
        } else {
          const body = `{
${keys.map((k) => `${ind(d + 1)}${formatPropertyKey(k)}: ${recur(v[k], d + 1)}`).join(`,
`)}
${ind(d)}}`;
          output = wrap(v, body);
        }
      }
      ancestors.delete(v);
      return output;
    }
    return String(v);
  }
  return recur(input, 0);
}
var CIRCULAR = "[Circular]";
function formatPropertyKey(name) {
  return typeof name === "string" ? JSON.stringify(name) : String(name);
}
function formatPath(path) {
  return path.map((key) => `[${formatPropertyKey(key)}]`).join("");
}
function formatDate(date) {
  try {
    return date.toISOString();
  } catch {
    return "Invalid Date";
  }
}
function safeToString(input) {
  try {
    const s = input.toString();
    return typeof s === "string" ? s : String(s);
  } catch {
    return "[toString threw]";
  }
}
function formatJson(input, options) {
  const ancestors = [];
  return JSON.stringify(input, function(key, value) {
    const original = Object.getOwnPropertyDescriptor(this, key)?.value;
    const redacted = hasProperty(original, symbolRedactable) ? redact(original) : redact(value);
    if (typeof redacted === "bigint") {
      return format(redacted);
    }
    if (typeof redacted !== "object" || redacted === null) {
      return redacted;
    }
    while (ancestors.length > 0 && ancestors[ancestors.length - 1] !== this) {
      ancestors.pop();
    }
    if (ancestors.includes(redacted)) {
      return;
    }
    ancestors.push(redacted);
    return redacted;
  }, options?.space) ?? "null";
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Inspectable.js
var NodeInspectSymbol = /* @__PURE__ */ Symbol.for("nodejs.util.inspect.custom");
var toJson = (input) => {
  try {
    input = redact(input);
    if (hasProperty(input, "toJSON") && isFunction(input["toJSON"]) && input["toJSON"].length === 0) {
      return input.toJSON();
    } else if (Array.isArray(input)) {
      return input.map(toJson);
    }
    return input;
  } catch {
    return "[toJSON threw]";
  }
};
var BaseProto = {
  toJSON() {
    return toJson(this);
  },
  [NodeInspectSymbol]() {
    return this.toJSON();
  },
  toString() {
    return format(this.toJSON());
  }
};

class Class2 {
  [NodeInspectSymbol]() {
    return this.toJSON();
  }
  toString() {
    return format(this.toJSON());
  }
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Utils.js
class SingleShotGen {
  called = false;
  self;
  constructor(self) {
    this.self = self;
  }
  next(a) {
    return this.called ? {
      value: a,
      done: true
    } : (this.called = true, {
      value: this.self,
      done: false
    });
  }
  [Symbol.iterator]() {
    return new SingleShotGen(this.self);
  }
}
var pickInternalCall = () => {
  const InternalTypeId = "~effect/Utils/internal";
  const standard = {
    [InternalTypeId]: (body) => {
      return body();
    }
  };
  const forced = {
    [InternalTypeId]: (body) => {
      try {
        return body();
      } finally {}
    }
  };
  const isNotOptimizedAway = standard[InternalTypeId](() => new Error().stack)?.includes(InternalTypeId) === true;
  return isNotOptimizedAway ? standard[InternalTypeId] : forced[InternalTypeId];
};
var internalCall = /* @__PURE__ */ pickInternalCall();

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/record.js
function assignProperty(self, key, value) {
  if (key === "__proto__") {
    Object.defineProperty(self, key, {
      value,
      writable: true,
      enumerable: true,
      configurable: true
    });
  } else {
    self[key] = value;
  }
}
function assignProperties(self, source) {
  for (const key of Reflect.ownKeys(source)) {
    if (Object.prototype.propertyIsEnumerable.call(source, key)) {
      assignProperty(self, key, source[key]);
    }
  }
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/core.js
var EffectTypeId = `~effect/Effect`;
var ExitTypeId = `~effect/Exit`;
var effectVariance = {
  _A: identity,
  _E: identity,
  _R: identity
};
var identifier = `${EffectTypeId}/identifier`;
var args = `${EffectTypeId}/args`;
var evaluate = `${EffectTypeId}/evaluate`;
var contA = `${EffectTypeId}/successCont`;
var contE = `${EffectTypeId}/failureCont`;
var contAll = `${EffectTypeId}/ensureCont`;
var Yield = /* @__PURE__ */ Symbol.for("effect/Effect/Yield");
var PipeInspectableProto = {
  pipe() {
    return pipeArguments(this, arguments);
  },
  toJSON() {
    return {
      ...this
    };
  },
  toString() {
    return format(this.toJSON(), {
      ignoreToString: true,
      space: 2
    });
  },
  [NodeInspectSymbol]() {
    return this.toJSON();
  }
};
var StructuralProto = {
  [symbol]() {
    return structureKeys(this, Object.keys(this));
  },
  [symbol2](that) {
    const selfKeys = Object.keys(this);
    const thatKeys = Object.keys(that);
    if (selfKeys.length !== thatKeys.length)
      return false;
    for (let i = 0;i < selfKeys.length; i++) {
      if (selfKeys[i] !== thatKeys[i] || !equals(this[selfKeys[i]], that[selfKeys[i]])) {
        return false;
      }
    }
    return true;
  }
};
var EffectProto = {
  [EffectTypeId]: effectVariance,
  ...PipeInspectableProto,
  [Symbol.iterator]() {
    return new SingleShotGen(this);
  },
  toJSON() {
    return {
      _id: "Effect",
      op: this[identifier],
      ...args in this ? {
        args: this[args]
      } : undefined
    };
  }
};
var isEffect = (u) => hasProperty(u, EffectTypeId);
var isExit = (u) => hasProperty(u, ExitTypeId);
var CauseTypeId = "~effect/Cause";
var CauseReasonTypeId = "~effect/Cause/Reason";
var isCause = (self) => hasProperty(self, CauseTypeId);
class CauseImpl {
  [CauseTypeId];
  reasons;
  constructor(failures) {
    this[CauseTypeId] = CauseTypeId;
    this.reasons = failures;
  }
  pipe() {
    return pipeArguments(this, arguments);
  }
  toJSON() {
    return {
      _id: "Cause",
      failures: this.reasons.map((f) => f.toJSON())
    };
  }
  toString() {
    return `Cause(${format(this.reasons)})`;
  }
  [NodeInspectSymbol]() {
    return this.toJSON();
  }
  [symbol2](that) {
    return isCause(that) && this.reasons.length === that.reasons.length && this.reasons.every((e, i) => equals(e, that.reasons[i]));
  }
  [symbol]() {
    return array(this.reasons);
  }
}
var annotationsMap = /* @__PURE__ */ new WeakMap;

class ReasonBase {
  [CauseReasonTypeId];
  annotations;
  _tag;
  constructor(_tag, annotations, originalError) {
    this[CauseReasonTypeId] = CauseReasonTypeId;
    this._tag = _tag;
    if (annotations !== constEmptyAnnotations && typeof originalError === "object" && originalError !== null && annotations.size > 0) {
      const prevAnnotations = annotationsMap.get(originalError);
      if (prevAnnotations) {
        annotations = new Map([...prevAnnotations, ...annotations]);
      }
      annotationsMap.set(originalError, annotations);
    }
    this.annotations = annotations;
  }
  annotate(annotations, options) {
    if (annotations.mapUnsafe.size === 0)
      return this;
    const newAnnotations = new Map(this.annotations);
    annotations.mapUnsafe.forEach((value, key) => {
      if (options?.overwrite !== true && newAnnotations.has(key))
        return;
      newAnnotations.set(key, value);
    });
    const self = Object.assign(Object.create(Object.getPrototypeOf(this)), this);
    self.annotations = newAnnotations;
    return self;
  }
  pipe() {
    return pipeArguments(this, arguments);
  }
  toString() {
    return format(this);
  }
  [NodeInspectSymbol]() {
    return this.toString();
  }
}
var constEmptyAnnotations = /* @__PURE__ */ new Map;

class Fail extends ReasonBase {
  error;
  constructor(error, annotations = constEmptyAnnotations) {
    super("Fail", annotations, error);
    this.error = error;
  }
  toString() {
    return `Fail(${format(this.error)})`;
  }
  toJSON() {
    return {
      _tag: "Fail",
      error: this.error
    };
  }
  [symbol2](that) {
    return isFailReason(that) && equals(this.error, that.error) && equals(this.annotations, that.annotations);
  }
  [symbol]() {
    return combine(string(this._tag))(combine(hash(this.error))(hash(this.annotations)));
  }
}
var causeFromReasons = (reasons) => new CauseImpl(reasons);
var causeFail = (error) => new CauseImpl([new Fail(error)]);

class Die extends ReasonBase {
  defect;
  constructor(defect, annotations = constEmptyAnnotations) {
    super("Die", annotations, defect);
    this.defect = defect;
  }
  toString() {
    return `Die(${format(this.defect)})`;
  }
  toJSON() {
    return {
      _tag: "Die",
      defect: this.defect
    };
  }
  [symbol2](that) {
    return isDieReason(that) && equals(this.defect, that.defect) && equals(this.annotations, that.annotations);
  }
  [symbol]() {
    return combine(string(this._tag))(combine(hash(this.defect))(hash(this.annotations)));
  }
}
var causeDie = (defect) => new CauseImpl([new Die(defect)]);
var causeAnnotate = /* @__PURE__ */ dual((args) => isCause(args[0]), (self, annotations, options) => {
  if (annotations.mapUnsafe.size === 0)
    return self;
  return new CauseImpl(self.reasons.map((f) => f.annotate(annotations, options)));
});
var isFailReason = (self) => self._tag === "Fail";
var isDieReason = (self) => self._tag === "Die";
var isInterruptReason = (self) => self._tag === "Interrupt";
function defaultEvaluate(_fiber) {
  return exitDie(`Effect.evaluate: Not implemented`);
}
var makePrimitiveProto = (options) => ({
  ...EffectProto,
  [identifier]: options.op,
  [evaluate]: options[evaluate] ?? defaultEvaluate,
  [contA]: options[contA],
  [contE]: options[contE],
  [contAll]: options[contAll]
});
var makePrimitive = (options) => {
  const Proto = makePrimitiveProto(options);
  return function() {
    const self = Object.create(Proto);
    self[args] = options.single === false ? arguments : arguments[0];
    return self;
  };
};
var makeExit = (options) => {
  const Proto = {
    [ExitTypeId]: ExitTypeId,
    _tag: options.op,
    get [options.prop]() {
      return this[args];
    },
    ...makePrimitiveProto(options),
    toString() {
      return `${options.op}(${format(this[args])})`;
    },
    toJSON() {
      return {
        _id: "Exit",
        _tag: options.op,
        [options.prop]: this[args]
      };
    },
    [symbol2](that) {
      return isExit(that) && that._tag === this._tag && equals(this[args], that[args]);
    },
    [symbol]() {
      return combine(string(options.op), hash(this[args]));
    }
  };
  return function(value) {
    const self = Object.create(Proto);
    self[args] = value;
    return self;
  };
};
var exitSucceed = /* @__PURE__ */ makeExit({
  op: "Success",
  prop: "value",
  [evaluate](fiber) {
    const cont = fiber.getCont(contA);
    return cont ? cont[contA](this[args], fiber, this) : fiber.yieldWith(this);
  }
});
var StackTraceKey = {
  key: "effect/Cause/StackTrace"
};
var InterruptorStackTrace = {
  key: "effect/Cause/InterruptorStackTrace"
};
var exitFailCause = /* @__PURE__ */ makeExit({
  op: "Failure",
  prop: "cause",
  [evaluate](fiber) {
    let cause = this[args];
    let annotated = false;
    if (fiber.currentStackFrame) {
      cause = causeAnnotate(cause, {
        mapUnsafe: new Map([[StackTraceKey.key, fiber.currentStackFrame]])
      });
      annotated = true;
    }
    let cont = fiber.getCont(contE);
    while (fiber.interruptible && fiber._interruptedCause && cont) {
      cont = fiber.getCont(contE);
    }
    return cont ? cont[contE](cause, fiber, annotated ? undefined : this) : fiber.yieldWith(annotated ? exitFailCause(cause) : this);
  }
});
var exitFail = (e) => exitFailCause(causeFail(e));
var exitDie = (defect) => exitFailCause(causeDie(defect));
var withFiber = /* @__PURE__ */ makePrimitive({
  op: "WithFiber",
  [evaluate](fiber) {
    return this[args](fiber);
  }
});
var YieldableError = /* @__PURE__ */ function() {

  class YieldableError extends globalThis.Error {
  }
  const proto = /* @__PURE__ */ makePrimitiveProto({
    op: "YieldableError",
    [evaluate]() {
      return exitFail(this);
    }
  });
  delete proto.toString;
  Object.assign(YieldableError.prototype, proto);
  return YieldableError;
}();
var Error2 = /* @__PURE__ */ function() {
  const plainArgsSymbol = /* @__PURE__ */ Symbol.for("effect/Data/Error/plainArgs");
  return class Base extends YieldableError {
    constructor(args) {
      super(args?.message, args?.cause ? {
        cause: args.cause
      } : undefined);
      if (args) {
        assignProperties(this, args);
        Object.defineProperty(this, plainArgsSymbol, {
          value: args,
          enumerable: false
        });
      }
    }
    toJSON() {
      return {
        ...this[plainArgsSymbol],
        ...this
      };
    }
  };
}();
var TaggedError = (tag) => {

  class Base extends Error2 {
    _tag = tag;
  }
  Base.prototype.name = tag;
  return Base;
};
var DoneTypeId = "~effect/Cause/Done";
var isDone = (u) => hasProperty(u, DoneTypeId);
var DoneVoid = {
  [DoneTypeId]: DoneTypeId,
  _tag: "Done",
  value: undefined
};
var Done = (value) => {
  if (value === undefined)
    return DoneVoid;
  return {
    [DoneTypeId]: DoneTypeId,
    _tag: "Done",
    value
  };
};
var doneVoid = /* @__PURE__ */ exitFail(DoneVoid);
var done = (value) => {
  if (value === undefined)
    return doneVoid;
  return exitFail(Done(value));
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Effectable.js
var Prototype2 = (options) => makePrimitiveProto({
  op: options.label,
  [evaluate]: options.evaluate
});

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Equivalence.js
var make = (isEquivalent) => (self, that) => self === that || isEquivalent(self, that);
var isStrictEquivalent = (x, y) => x === y;
var strictEqual = () => isStrictEquivalent;
function Tuple(elements) {
  return make((self, that) => {
    if (self.length !== that.length) {
      return false;
    }
    for (let i = 0;i < self.length; i++) {
      if (!elements[i](self[i], that[i])) {
        return false;
      }
    }
    return true;
  });
}
function Array_(item) {
  return make((self, that) => {
    if (self.length !== that.length)
      return false;
    for (let i = 0;i < self.length; i++) {
      if (!item(self[i], that[i]))
        return false;
    }
    return true;
  });
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/option.js
var TypeId = "~effect/data/Option";
var CommonProto = {
  [TypeId]: {
    _A: (_) => _
  },
  ...PipeInspectableProto,
  [Symbol.iterator]() {
    return new SingleShotGen(this);
  }
};
var SomeProto = /* @__PURE__ */ Object.defineProperty(/* @__PURE__ */ Object.assign(/* @__PURE__ */ Object.create(CommonProto), {
  _tag: "Some",
  _op: "Some",
  [symbol2](that) {
    return isOption(that) && isSome(that) && equals(this.value, that.value);
  },
  [symbol]() {
    return combine(hash(this._tag))(hash(this.value));
  },
  toString() {
    return `some(${format(this.value)})`;
  },
  toJSON() {
    return {
      _id: "Option",
      _tag: this._tag,
      value: toJson(this.value)
    };
  }
}), "valueOrUndefined", {
  get() {
    return this.value;
  }
});
var NoneHash = /* @__PURE__ */ hash("None");
var NoneProto = /* @__PURE__ */ Object.assign(/* @__PURE__ */ Object.create(CommonProto), {
  _tag: "None",
  _op: "None",
  valueOrUndefined: undefined,
  [symbol2](that) {
    return isOption(that) && isNone(that);
  },
  [symbol]() {
    return NoneHash;
  },
  toString() {
    return `none()`;
  },
  toJSON() {
    return {
      _id: "Option",
      _tag: this._tag
    };
  }
});
var isOption = (input) => hasProperty(input, TypeId);
var isNone = (fa) => fa._tag === "None";
var isSome = (fa) => fa._tag === "Some";
var none = /* @__PURE__ */ Object.create(NoneProto);
var some = (value) => {
  const a = Object.create(SomeProto);
  a.value = value;
  return a;
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/result.js
var TypeId2 = "~effect/data/Result";
var CommonProto2 = {
  [TypeId2]: {
    _A: (_) => _,
    _E: (_) => _
  },
  ...PipeInspectableProto,
  [Symbol.iterator]() {
    return new SingleShotGen(this);
  }
};
var SuccessProto = /* @__PURE__ */ Object.assign(/* @__PURE__ */ Object.create(CommonProto2), {
  _tag: "Success",
  _op: "Success",
  [symbol2](that) {
    return isResult(that) && isSuccess(that) && equals(this.success, that.success);
  },
  [symbol]() {
    return combine(hash(this._tag))(hash(this.success));
  },
  toString() {
    return `success(${format(this.success)})`;
  },
  toJSON() {
    return {
      _id: "Result",
      _tag: this._tag,
      value: toJson(this.success)
    };
  }
});
var FailureProto = /* @__PURE__ */ Object.assign(/* @__PURE__ */ Object.create(CommonProto2), {
  _tag: "Failure",
  _op: "Failure",
  [symbol2](that) {
    return isResult(that) && isFailure(that) && equals(this.failure, that.failure);
  },
  [symbol]() {
    return combine(hash(this._tag))(hash(this.failure));
  },
  toString() {
    return `failure(${format(this.failure)})`;
  },
  toJSON() {
    return {
      _id: "Result",
      _tag: this._tag,
      failure: toJson(this.failure)
    };
  }
});
var isResult = (input) => hasProperty(input, TypeId2);
var isFailure = (result) => result._tag === "Failure";
var isSuccess = (result) => result._tag === "Success";
var fail = (failure) => {
  const a = Object.create(FailureProto);
  a.failure = failure;
  return a;
};
var succeed = (success) => {
  const a = Object.create(SuccessProto);
  a.success = success;
  return a;
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Order.js
function make2(compare) {
  return (self, that) => self === that ? 0 : compare(self, that);
}
var Number2 = /* @__PURE__ */ make2((self, that) => {
  if (globalThis.Number.isNaN(self) && globalThis.Number.isNaN(that))
    return 0;
  if (globalThis.Number.isNaN(self))
    return -1;
  if (globalThis.Number.isNaN(that))
    return 1;
  return self < that ? -1 : 1;
});
var mapInput = /* @__PURE__ */ dual(2, (self, f) => make2((b1, b2) => self(f(b1), f(b2))));
var isLessThan = (O) => dual(2, (self, that) => O(self, that) === -1);
var isGreaterThan = (O) => dual(2, (self, that) => O(self, that) === 1);
var isLessThanOrEqualTo = (O) => dual(2, (self, that) => O(self, that) !== 1);
var isGreaterThanOrEqualTo = (O) => dual(2, (self, that) => O(self, that) !== -1);
var min = (O) => dual(2, (self, that) => self === that || O(self, that) < 1 ? self : that);
var max = (O) => dual(2, (self, that) => self === that || O(self, that) > -1 ? self : that);

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Option.js
var none2 = () => none;
var some2 = some;
var isNone2 = isNone;
var isSome2 = isSome;
var match = /* @__PURE__ */ dual(2, (self, {
  onNone,
  onSome
}) => isNone2(self) ? onNone() : onSome(self.value));
var getOrElse = /* @__PURE__ */ dual(2, (self, onNone) => isNone2(self) ? onNone() : self.value);
var fromNullishOr = (a) => a == null ? none2() : some2(a);
var getOrUndefined = /* @__PURE__ */ getOrElse(constUndefined);
var map = /* @__PURE__ */ dual(2, (self, f) => isNone2(self) ? none2() : some2(f(self.value)));
var filter = /* @__PURE__ */ dual(2, (self, predicate) => isNone2(self) ? none2() : predicate(self.value) ? some2(self.value) : none2());

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Context.js
var ServiceTypeId = "~effect/Context/Service";
var Service = function() {
  function KeyClass() {}
  const self = KeyClass;
  Object.setPrototypeOf(self, ServiceProto);
  const init = (key, options) => {
    self.key = key;
    if (options?.defaultValue) {
      self[ReferenceTypeId] = ReferenceTypeId;
      self.defaultValue = options.defaultValue;
    }
    if (options?.make) {
      self.make = options.make;
    }
    if (options?.fiberCached) {
      cacheKeys.add(key);
    }
    return self;
  };
  return arguments.length > 0 ? init(arguments[0], arguments[1]) : init;
};
var ServiceProto = {
  [ServiceTypeId]: ServiceTypeId,
  .../* @__PURE__ */ Prototype2({
    label: "Service",
    evaluate(fiber) {
      return exitSucceed(get(fiber.context, this));
    }
  }),
  toJSON() {
    return {
      _id: "Service",
      key: this.key
    };
  },
  of(self) {
    return self;
  },
  context(self) {
    return make3(this, self);
  },
  use(f) {
    return withFiber((fiber) => f(get(fiber.context, this)));
  },
  useSync(f) {
    return withFiber((fiber) => exitSucceed(f(get(fiber.context, this))));
  }
};
var cacheKeys = /* @__PURE__ */ new Set;
var ReferenceTypeId = "~effect/Context/Reference";
var TypeId3 = "~effect/Context";
var MaxDepth = 8;
var FlattenAfterBaseHits = 8;
var makeImpl = (cacheRoot, base, overlay, depth) => {
  const self = Object.create(Proto);
  self.cacheRoot = cacheRoot ?? self;
  self.base = base;
  self.overlay = overlay;
  self.depth = depth;
  self._flat = undefined;
  self.baseHits = 0;
  return self;
};
var applyOverlays = (map, overlay) => {
  if (!overlay)
    return;
  applyOverlays(map, overlay.parent);
  map.set(overlay.key, overlay.value);
};
var flatten = (self) => {
  if (self._flat)
    return self._flat;
  if (!self.overlay)
    return self._flat = self.base;
  const map = new Map(self.base);
  applyOverlays(map, self.overlay);
  return self._flat = map;
};
var withFlat = (self, f) => {
  const map = new Map(self.mapUnsafe);
  f(map);
  return makeUnsafe(map);
};
var notFound = /* @__PURE__ */ Symbol();
var lookup = (self, key) => {
  const impl = self;
  for (let overlay = impl.overlay;overlay; overlay = overlay.parent) {
    if (overlay.key === key)
      return overlay.value;
  }
  const value = impl.base.get(key);
  if (value === undefined && !impl.base.has(key))
    return notFound;
  if (impl.overlay && ++impl.baseHits >= FlattenAfterBaseHits) {
    impl.base = flatten(impl);
    impl.overlay = undefined;
    impl.depth = 0;
  }
  return value;
};
var makeUnsafe = (mapUnsafe) => makeImpl(undefined, mapUnsafe, undefined, 0);
var Proto = {
  get mapUnsafe() {
    return flatten(this);
  },
  ...PipeInspectableProto,
  [TypeId3]: {
    _Services: (_) => _
  },
  toJSON() {
    return {
      _id: "Context",
      services: Array.from(this.mapUnsafe).map(([key, value]) => ({
        key,
        value
      }))
    };
  },
  [symbol2](that) {
    if (!isContext(that))
      return false;
    const self = this.mapUnsafe;
    const other = that.mapUnsafe;
    if (self.size !== other.size)
      return false;
    for (const [key, value] of self) {
      if (!other.has(key) || !equals(value, other.get(key)))
        return false;
    }
    return true;
  },
  [symbol]() {
    return number(this.mapUnsafe.size);
  }
};
var hasSameCache = (self, that) => self.cacheRoot === that.cacheRoot;
var isContext = (u) => hasProperty(u, TypeId3);
var isReference = (u) => !!u[ReferenceTypeId];
var empty = () => emptyContext2;
var emptyContext2 = /* @__PURE__ */ makeUnsafe(/* @__PURE__ */ new Map);
var make3 = (key, service) => makeUnsafe(new Map([[key.key, service]]));
var add = /* @__PURE__ */ dual(3, (self, key, service) => addUnsafe(self, key.key, service));
var addUnsafe = (self, key, service) => {
  const impl = self;
  const cacheRoot = cacheKeys.has(key) ? undefined : impl.cacheRoot;
  if (impl.depth >= MaxDepth) {
    const map = new Map(impl.mapUnsafe);
    map.set(key, service);
    return makeImpl(cacheRoot, map, undefined, 0);
  }
  return makeImpl(cacheRoot, impl.base, {
    key,
    value: service,
    parent: impl.overlay
  }, impl.depth + 1);
};
var getOrUndefined2 = /* @__PURE__ */ dual(2, (self, key) => getOrUndefinedUnsafe(self, key.key));
var getOrUndefinedUnsafe = (self, key) => {
  const value = lookup(self, key);
  return value === notFound ? undefined : value;
};
var getUnsafe = /* @__PURE__ */ dual(2, (self, service) => {
  const value = lookup(self, service.key);
  if (value === notFound) {
    if (isReference(service))
      return getDefaultValue(service);
    throw serviceNotFoundError(service);
  }
  return value;
});
var get = getUnsafe;
var defaultValueCacheKey = "~effect/Context/defaultValue";
var getDefaultValue = (ref) => {
  if (defaultValueCacheKey in ref) {
    return ref[defaultValueCacheKey];
  }
  return ref[defaultValueCacheKey] = ref.defaultValue();
};
var serviceNotFoundError = (service) => {
  const error = new Error(`Service not found${service.key ? `: ${String(service.key)}` : ""}`);
  if (error.stack) {
    const lines = error.stack.split(`
`);
    lines.splice(1, 3);
    error.stack = lines.join(`
`);
  }
  return error;
};
var merge = /* @__PURE__ */ dual(2, (self, that) => {
  if (self.mapUnsafe.size === 0)
    return that;
  if (that.mapUnsafe.size === 0)
    return self;
  return withFlat(self, (map) => that.mapUnsafe.forEach((value, key) => map.set(key, value)));
});
var mergeAll = (...ctxs) => {
  const map = new Map;
  for (let i = 0;i < ctxs.length; i++) {
    ctxs[i].mapUnsafe.forEach((value, key) => {
      map.set(key, value);
    });
  }
  return makeUnsafe(map);
};
var Reference = Service;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/array.js
var isArrayNonEmpty = (self) => self.length > 0;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Result.js
var succeed2 = succeed;
var fail2 = fail;
var try_ = (evaluate) => {
  if (isFunction(evaluate)) {
    try {
      return succeed2(evaluate());
    } catch (e) {
      return fail2(e);
    }
  } else {
    try {
      return succeed2(evaluate.try());
    } catch (e) {
      return fail2(evaluate.catch(e));
    }
  }
};
var isFailure2 = isFailure;
var isSuccess2 = isSuccess;
var match2 = /* @__PURE__ */ dual(2, (self, {
  onFailure,
  onSuccess
}) => isFailure2(self) ? onFailure(self.failure) : onSuccess(self.success));

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Tuple.js
var makeEquivalence = Tuple;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Iterable.js
var headUnsafe = (self) => {
  const iterator = self[Symbol.iterator]();
  const result = iterator.next();
  if (result.done)
    throw new Error("headUnsafe: empty iterable");
  return result.value;
};
var constEmpty = {
  [Symbol.iterator]() {
    return constEmptyIterator;
  }
};
var constEmptyIterator = {
  next() {
    return {
      done: true,
      value: undefined
    };
  }
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Record.js
var has = /* @__PURE__ */ dual(2, (self, key) => Object.hasOwn(self, key));
var map2 = /* @__PURE__ */ dual(2, (self, f) => {
  const out = {
    ...self
  };
  for (const key of keys(self)) {
    assignProperty(out, key, f(self[key], key));
  }
  return out;
});
var keys = (self) => Object.keys(self);
var isSubrecordBy = (equivalence) => dual(2, (self, that) => {
  for (const key of keys(self)) {
    if (!has(that, key) || !equivalence(self[key], that[key])) {
      return false;
    }
  }
  return true;
});
var makeEquivalence2 = (equivalence) => {
  const is = isSubrecordBy(equivalence);
  return (self, that) => is(self, that) && is(that, self);
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Array.js
var Array2 = globalThis.Array;
var fromIterable = (collection) => Array2.isArray(collection) ? collection : Array2.from(collection);
var append = /* @__PURE__ */ dual(2, (self, last) => [...self, last]);
var appendAll = /* @__PURE__ */ dual(2, (self, that) => fromIterable(self).concat(fromIterable(that)));
var isArray = Array2.isArray;
var isArrayNonEmpty2 = isArrayNonEmpty;
var isReadonlyArrayNonEmpty = isArrayNonEmpty;
var hashBucketsAdd = (buckets, value) => {
  const hash2 = hash(value);
  const bucket = buckets.get(hash2);
  if (bucket === undefined) {
    buckets.set(hash2, [value]);
    return true;
  }
  for (const previous of bucket) {
    if (equals(previous, value)) {
      return false;
    }
  }
  bucket.push(value);
  return true;
};
var union = /* @__PURE__ */ dual(2, (self, that) => {
  const a = fromIterable(self);
  const b = fromIterable(that);
  if (isReadonlyArrayNonEmpty(a)) {
    return isReadonlyArrayNonEmpty(b) ? dedupe(appendAll(a, b)) : a;
  }
  return b;
});
var empty2 = () => [];
var of = (a) => [a];
var map3 = /* @__PURE__ */ dual(2, (self, f) => self.map(f));
var makeEquivalence3 = Array_;
var dedupe = (self) => {
  const input = fromIterable(self);
  if (input.length < 2) {
    return [...input];
  }
  const buckets = new Map;
  const out = [];
  for (const value of input) {
    if (hashBucketsAdd(buckets, value)) {
      out.push(value);
    }
  }
  return out;
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Duration.js
var TypeId4 = "~effect/time/Duration";
var bigint0 = /* @__PURE__ */ BigInt(0);
var bigint1 = /* @__PURE__ */ BigInt(1);
var bigint2 = /* @__PURE__ */ BigInt(2);
var bigint10 = /* @__PURE__ */ BigInt(10);
var bigint24 = /* @__PURE__ */ BigInt(24);
var bigint60 = /* @__PURE__ */ BigInt(60);
var bigint1e3 = /* @__PURE__ */ BigInt(1000);
var bigint1e6 = /* @__PURE__ */ BigInt(1e6);
var roundTiesAwayFromZero = (input) => BigInt(input < 0 ? Math.ceil(input - 0.5) : Math.floor(input + 0.5));
var roundMillisToNanos = (millis) => roundTiesAwayFromZero(millis * 1e6);
var parseNanos = (input, scale) => {
  const decimalIndex = input.indexOf(".");
  if (decimalIndex === -1)
    return BigInt(input) * scale;
  const isNegative = input[0] === "-";
  const fractional = input.slice(decimalIndex + 1);
  const fractionalScale = bigint10 ** BigInt(fractional.length);
  const scaled = (BigInt(input.slice(isNegative ? 1 : 0, decimalIndex)) * fractionalScale + BigInt(fractional)) * scale;
  const rounded = scaled / fractionalScale + (scaled % fractionalScale * bigint2 >= fractionalScale ? bigint1 : bigint0);
  return isNegative ? -rounded : rounded;
};
var DURATION_REGEXP = /^(-?\d+(?:\.\d+)?)\s+(nanos?|micros?|millis?|seconds?|minutes?|hours?|days?|weeks?)$/;
var fromInputUnsafe = (input) => {
  switch (typeof input) {
    case "number":
      return millis(input);
    case "bigint":
      return nanos(input);
    case "string": {
      if (input === "Infinity") {
        return infinity;
      }
      if (input === "-Infinity") {
        return negativeInfinity;
      }
      const match = DURATION_REGEXP.exec(input);
      if (!match)
        break;
      const [_, valueStr, unit] = match;
      if (unit === "nano" || unit === "nanos") {
        return nanos(parseNanos(valueStr, bigint1));
      }
      if (unit === "micro" || unit === "micros") {
        return nanos(parseNanos(valueStr, bigint1e3));
      }
      const value = Number(valueStr);
      switch (unit) {
        case "milli":
        case "millis":
          return millis(value);
        case "second":
        case "seconds":
          return seconds(value);
        case "minute":
        case "minutes":
          return minutes(value);
        case "hour":
        case "hours":
          return hours(value);
        case "day":
        case "days":
          return days(value);
        case "week":
        case "weeks":
          return weeks(value);
      }
      break;
    }
    case "object": {
      if (input === null)
        break;
      if (TypeId4 in input)
        return input;
      if (Array.isArray(input)) {
        if (input.length !== 2 || !input.every(isNumber)) {
          return invalid(input);
        }
        if (Number.isNaN(input[0]) || Number.isNaN(input[1])) {
          return zero;
        }
        if (input[0] === -Infinity || input[1] === -Infinity) {
          return negativeInfinity;
        }
        if (input[0] === Infinity || input[1] === Infinity) {
          return infinity;
        }
        return make4(roundTiesAwayFromZero(input[0] * 1e9 + input[1]));
      }
      const obj = input;
      let millis = 0;
      if (obj.weeks)
        millis += obj.weeks * 604800000;
      if (obj.days)
        millis += obj.days * 86400000;
      if (obj.hours)
        millis += obj.hours * 3600000;
      if (obj.minutes)
        millis += obj.minutes * 60000;
      if (obj.seconds)
        millis += obj.seconds * 1000;
      if (obj.milliseconds)
        millis += obj.milliseconds;
      if (!obj.microseconds && !obj.nanoseconds)
        return make4(millis);
      return make4(roundTiesAwayFromZero(millis * 1e6 + (obj.microseconds ?? 0) * 1000 + (obj.nanoseconds ?? 0)));
    }
  }
  return invalid(input);
};
var invalid = (input) => {
  throw new Error(`Invalid Input: ${input}`);
};
var zeroDurationValue = {
  _tag: "Millis",
  millis: 0
};
var infinityDurationValue = {
  _tag: "Infinity"
};
var negativeInfinityDurationValue = {
  _tag: "NegativeInfinity"
};
var DurationProto = {
  [TypeId4]: TypeId4,
  [symbol]() {
    switch (this.value._tag) {
      case "Millis": {
        const nanos = this.value.millis * 1e6;
        return Number.isFinite(nanos) ? hash(roundTiesAwayFromZero(nanos)) : number(this.value.millis);
      }
      case "Nanos":
        return hash(this.value.nanos);
      default:
        return structure(this.value);
    }
  },
  [symbol2](that) {
    return isDuration(that) && equals2(this, that);
  },
  toString() {
    switch (this.value._tag) {
      case "Infinity":
        return "Infinity";
      case "NegativeInfinity":
        return "-Infinity";
      case "Nanos":
        return `${this.value.nanos} nanos`;
      case "Millis":
        return `${this.value.millis} millis`;
    }
  },
  toJSON() {
    switch (this.value._tag) {
      case "Millis":
        return {
          _id: "Duration",
          _tag: "Millis",
          millis: this.value.millis
        };
      case "Nanos":
        return {
          _id: "Duration",
          _tag: "Nanos",
          nanos: String(this.value.nanos)
        };
      case "Infinity":
        return {
          _id: "Duration",
          _tag: "Infinity"
        };
      case "NegativeInfinity":
        return {
          _id: "Duration",
          _tag: "NegativeInfinity"
        };
    }
  },
  [NodeInspectSymbol]() {
    return this.toJSON();
  },
  pipe() {
    return pipeArguments(this, arguments);
  }
};
var make4 = (input) => {
  const duration = Object.create(DurationProto);
  if (typeof input === "number") {
    if (isNaN(input) || input === 0 || Object.is(input, -0)) {
      duration.value = zeroDurationValue;
    } else if (!Number.isFinite(input)) {
      duration.value = input > 0 ? infinityDurationValue : negativeInfinityDurationValue;
    } else if (!Number.isInteger(input)) {
      duration.value = {
        _tag: "Nanos",
        nanos: roundMillisToNanos(input)
      };
    } else {
      duration.value = {
        _tag: "Millis",
        millis: input
      };
    }
  } else if (input === bigint0) {
    duration.value = zeroDurationValue;
  } else {
    duration.value = {
      _tag: "Nanos",
      nanos: input
    };
  }
  return duration;
};
var isDuration = (u) => hasProperty(u, TypeId4);
var isZero = (self) => {
  switch (self.value._tag) {
    case "Millis":
      return self.value.millis === 0;
    case "Nanos":
      return self.value.nanos === bigint0;
    case "Infinity":
    case "NegativeInfinity":
      return false;
  }
};
var isNegative = (self) => {
  switch (self.value._tag) {
    case "Millis":
      return self.value.millis < 0;
    case "Nanos":
      return self.value.nanos < bigint0;
    case "NegativeInfinity":
      return true;
    case "Infinity":
      return false;
  }
};
var abs = (self) => {
  switch (self.value._tag) {
    case "Infinity":
    case "NegativeInfinity":
      return infinity;
    case "Millis":
      return self.value.millis < 0 ? make4(-self.value.millis) : self;
    case "Nanos":
      return self.value.nanos < bigint0 ? make4(-self.value.nanos) : self;
  }
};
var zero = /* @__PURE__ */ make4(0);
var infinity = /* @__PURE__ */ make4(Infinity);
var negativeInfinity = /* @__PURE__ */ make4(-Infinity);
var nanos = (nanos) => make4(nanos);
var millis = (millis) => make4(millis);
var seconds = (seconds) => make4(seconds * 1000);
var minutes = (minutes) => make4(minutes * 60000);
var hours = (hours) => make4(hours * 3600000);
var days = (days) => make4(days * 86400000);
var weeks = (weeks) => make4(weeks * 604800000);
var toMillis = (self) => match3(fromInputUnsafe(self), {
  onMillis: identity,
  onNanos: (nanos) => Number(nanos) / 1e6,
  onInfinity: () => Infinity,
  onNegativeInfinity: () => -Infinity
});
var toNanosUnsafe = (input) => {
  const self = fromInputUnsafe(input);
  switch (self.value._tag) {
    case "Infinity":
    case "NegativeInfinity":
      throw new Error("Cannot convert infinite duration to nanos");
    case "Nanos":
      return self.value.nanos;
    case "Millis":
      return roundMillisToNanos(self.value.millis);
  }
};
var match3 = /* @__PURE__ */ dual(2, (self, options) => {
  switch (self.value._tag) {
    case "Millis":
      return options.onMillis(self.value.millis);
    case "Nanos":
      return options.onNanos(self.value.nanos);
    case "Infinity":
      return options.onInfinity();
    case "NegativeInfinity":
      return (options.onNegativeInfinity ?? options.onInfinity)();
  }
});
var matchPair = /* @__PURE__ */ dual(3, (self, that, options) => {
  if (self.value._tag === "Infinity" || self.value._tag === "NegativeInfinity" || that.value._tag === "Infinity" || that.value._tag === "NegativeInfinity")
    return options.onInfinity(self, that);
  if (self.value._tag === "Millis") {
    return that.value._tag === "Millis" ? options.onMillis(self.value.millis, that.value.millis) : options.onNanos(toNanosUnsafe(self), that.value.nanos);
  } else {
    return options.onNanos(self.value.nanos, toNanosUnsafe(that));
  }
});
var Order = /* @__PURE__ */ make2((self, that) => matchPair(self, that, {
  onMillis: (self, that) => self < that ? -1 : self > that ? 1 : 0,
  onNanos: (self, that) => self < that ? -1 : self > that ? 1 : 0,
  onInfinity: (self, that) => {
    if (self.value._tag === that.value._tag)
      return 0;
    if (self.value._tag === "Infinity")
      return 1;
    if (self.value._tag === "NegativeInfinity")
      return -1;
    if (that.value._tag === "Infinity")
      return -1;
    return 1;
  }
}));
var Equivalence = (self, that) => matchPair(self, that, {
  onMillis: (self, that) => self === that,
  onNanos: (self, that) => self === that,
  onInfinity: (self, that) => self.value._tag === that.value._tag
});
var min2 = /* @__PURE__ */ min(Order);
var max2 = /* @__PURE__ */ max(Order);
var equals2 = /* @__PURE__ */ dual(2, (self, that) => Equivalence(self, that));
var parts = (self) => {
  if (self.value._tag === "Infinity") {
    return {
      days: Infinity,
      hours: Infinity,
      minutes: Infinity,
      seconds: Infinity,
      millis: Infinity,
      nanos: Infinity
    };
  }
  if (self.value._tag === "NegativeInfinity") {
    return {
      days: -Infinity,
      hours: -Infinity,
      minutes: -Infinity,
      seconds: -Infinity,
      millis: -Infinity,
      nanos: -Infinity
    };
  }
  const n = toNanosUnsafe(self);
  const neg = n < bigint0;
  const a = neg ? -n : n;
  const ms = a / bigint1e6;
  const sec = ms / bigint1e3;
  const min = sec / bigint60;
  const hr = min / bigint60;
  const d = hr / bigint24;
  const sign = neg ? -1 : 1;
  return {
    days: sign * Number(d),
    hours: sign * Number(hr % bigint24),
    minutes: sign * Number(min % bigint60),
    seconds: sign * Number(sec % bigint60),
    millis: sign * Number(ms % bigint1e3),
    nanos: sign * Number(a % bigint1e6)
  };
};
var format2 = (self) => {
  if (self.value._tag === "Infinity") {
    return "Infinity";
  }
  if (self.value._tag === "NegativeInfinity") {
    return "-Infinity";
  }
  if (isZero(self)) {
    return "0";
  }
  if (isNegative(self)) {
    return "-" + format2(abs(self));
  }
  const fragments = parts(self);
  const pieces = [];
  if (fragments.days !== 0) {
    pieces.push(`${fragments.days}d`);
  }
  if (fragments.hours !== 0) {
    pieces.push(`${fragments.hours}h`);
  }
  if (fragments.minutes !== 0) {
    pieces.push(`${fragments.minutes}m`);
  }
  if (fragments.seconds !== 0) {
    pieces.push(`${fragments.seconds}s`);
  }
  if (fragments.millis !== 0) {
    pieces.push(`${fragments.millis}ms`);
  }
  if (fragments.nanos !== 0) {
    pieces.push(`${fragments.nanos}ns`);
  }
  return pieces.join(" ");
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Scheduler.js
var Scheduler = /* @__PURE__ */ Reference("effect/Scheduler", {
  fiberCached: true,
  defaultValue: () => new MixedScheduler
});
var setImmediate = "setImmediate" in globalThis ? (f) => {
  const timer = globalThis.setImmediate(f);
  return () => globalThis.clearImmediate(timer);
} : (f) => {
  const timer = setTimeout(f, 0);
  return () => clearTimeout(timer);
};
var setMicrotask = (f) => {
  let cancelled = false;
  Promise.resolve().then(() => {
    if (!cancelled)
      f();
  });
  return () => {
    cancelled = true;
  };
};

class PriorityBuckets {
  buckets = [];
  scheduleTask(task, priority) {
    const buckets = this.buckets;
    const len = buckets.length;
    let bucket;
    let index = 0;
    for (;index < len; index++) {
      if (buckets[index][0] > priority)
        break;
      bucket = buckets[index];
    }
    if (bucket && bucket[0] === priority) {
      bucket[1].push(task);
    } else if (index === len) {
      buckets.push([priority, [task]]);
    } else {
      buckets.splice(index, 0, [priority, [task]]);
    }
  }
  drain() {
    const buckets = this.buckets;
    this.buckets = [];
    return buckets;
  }
}

class MixedScheduler {
  executionMode;
  setImmediate;
  constructor(executionMode = "async", setImmediateFn) {
    this.executionMode = executionMode;
    this.setImmediate = setImmediateFn ?? (executionMode === "sync" ? setMicrotask : setImmediate);
  }
  shouldYield(fiber) {
    return fiber.currentOpCount >= fiber.maxOpsBeforeYield;
  }
  makeDispatcher() {
    return new MixedSchedulerDispatcher(this.setImmediate);
  }
}

class MixedSchedulerDispatcher {
  tasks = /* @__PURE__ */ new PriorityBuckets;
  running = undefined;
  setImmediate;
  constructor(setImmediateFn = setImmediate) {
    this.setImmediate = setImmediateFn;
  }
  scheduleTask(task, priority) {
    this.tasks.scheduleTask(task, priority);
    if (this.running === undefined) {
      this.running = this.setImmediate(this.afterScheduled);
    }
  }
  afterScheduled = () => {
    this.running = undefined;
    this.runTasks();
  };
  runTasks() {
    const buckets = this.tasks.drain();
    for (let i = 0;i < buckets.length; i++) {
      const toRun = buckets[i][1];
      for (let j = 0;j < toRun.length; j++) {
        toRun[j]();
      }
    }
  }
  flush() {
    while (this.tasks.buckets.length > 0) {
      if (this.running !== undefined) {
        this.running();
        this.running = undefined;
      }
      this.runTasks();
    }
  }
}
var MaxOpsBeforeYield = /* @__PURE__ */ Reference("effect/Scheduler/MaxOpsBeforeYield", {
  fiberCached: true,
  defaultValue: () => 2048
});
var PreventSchedulerYield = /* @__PURE__ */ Reference("effect/Scheduler/PreventSchedulerYield", {
  fiberCached: true,
  defaultValue: () => false
});

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Data.js
var Class3 = class extends Class {
  constructor(props) {
    super();
    if (props) {
      assignProperties(this, props);
    }
  }
};
var TaggedError2 = TaggedError;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Encoding.js
var EncodingErrorTypeId = "~effect/encoding/EncodingError";

class EncodingError extends (/* @__PURE__ */ TaggedError2("EncodingError")) {
  [EncodingErrorTypeId] = EncodingErrorTypeId;
}
var encodeBase64 = (input) => typeof input === "string" ? base64EncodeUint8Array(encoder.encode(input)) : base64EncodeUint8Array(input);
var decodeBase64 = (str) => {
  const stripped = stripCrlf(str);
  const length = stripped.length;
  if (length % 4 !== 0) {
    return fail2(new EncodingError({
      kind: "Decode",
      module: "Base64",
      input: stripped,
      message: `Length must be a multiple of 4, but is ${length}`
    }));
  }
  const index = stripped.indexOf("=");
  if (index !== -1 && (index < length - 2 || index === length - 2 && stripped[length - 1] !== "=")) {
    return fail2(new EncodingError({
      kind: "Decode",
      module: "Base64",
      input: stripped,
      message: `Found a '=' character, but it is not at the end`
    }));
  }
  try {
    const missingOctets = stripped.endsWith("==") ? 2 : stripped.endsWith("=") ? 1 : 0;
    const result = new Uint8Array(3 * (length / 4) - missingOctets);
    for (let i = 0, j = 0;i < length; i += 4, j += 3) {
      const buffer = getBase64Code(stripped.charCodeAt(i)) << 18 | getBase64Code(stripped.charCodeAt(i + 1)) << 12 | getBase64Code(stripped.charCodeAt(i + 2)) << 6 | getBase64Code(stripped.charCodeAt(i + 3));
      result[j] = buffer >> 16;
      result[j + 1] = buffer >> 8 & 255;
      result[j + 2] = buffer & 255;
    }
    return succeed2(result);
  } catch (e) {
    return fail2(new EncodingError({
      kind: "Decode",
      module: "Base64",
      input: stripped,
      message: e instanceof Error ? e.message : "Invalid input"
    }));
  }
};
var randomHex = (length) => {
  let result = "";
  for (let i = length >>> 3;i > 0; i--) {
    const word = Math.random() * 4294967296 >>> 0;
    result += byteToHex[word >>> 24] + byteToHex[word >>> 16 & 255] + byteToHex[word >>> 8 & 255] + byteToHex[word & 255];
  }
  return result;
};
var encoder = /* @__PURE__ */ new TextEncoder;
var stripCrlf = (str) => str.replace(/[\n\r]/g, "");
var base64EncodeUint8Array = (bytes) => {
  const length = bytes.length;
  let result = "";
  let i;
  for (i = 2;i < length; i += 3) {
    result += base64abc[bytes[i - 2] >> 2];
    result += base64abc[(bytes[i - 2] & 3) << 4 | bytes[i - 1] >> 4];
    result += base64abc[(bytes[i - 1] & 15) << 2 | bytes[i] >> 6];
    result += base64abc[bytes[i] & 63];
  }
  if (i === length + 1) {
    result += base64abc[bytes[i - 2] >> 2];
    result += base64abc[(bytes[i - 2] & 3) << 4];
    result += "==";
  }
  if (i === length) {
    result += base64abc[bytes[i - 2] >> 2];
    result += base64abc[(bytes[i - 2] & 3) << 4 | bytes[i - 1] >> 4];
    result += base64abc[(bytes[i - 1] & 15) << 2];
    result += "=";
  }
  return result;
};
function getBase64Code(charCode) {
  if (charCode >= base64codes.length) {
    throw new TypeError(`Invalid character ${String.fromCharCode(charCode)}`);
  }
  const code = base64codes[charCode];
  if (code === 255) {
    throw new TypeError(`Invalid character ${String.fromCharCode(charCode)}`);
  }
  return code;
}
var base64abc = ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M", "N", "O", "P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z", "a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "l", "m", "n", "o", "p", "q", "r", "s", "t", "u", "v", "w", "x", "y", "z", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "+", "/"];
var base64codes = [255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 62, 255, 255, 255, 63, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 255, 255, 255, 0, 255, 255, 255, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 255, 255, 255, 255, 255, 255, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51];
var byteToHex = [];
for (let i = 0;i < 256; i++) {
  byteToHex.push(i.toString(16).padStart(2, "0"));
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Tracer.js
var ParentSpanKey = "effect/Tracer/ParentSpan";

class ParentSpan extends (/* @__PURE__ */ Service()(ParentSpanKey, {
  fiberCached: true
})) {
}
var make5 = (options) => options;
var DisablePropagation = /* @__PURE__ */ Reference("effect/Tracer/DisablePropagation", {
  defaultValue: constFalse
});
var CurrentTraceLevel = /* @__PURE__ */ Reference("effect/Tracer/CurrentTraceLevel", {
  defaultValue: () => "Info"
});
var MinimumTraceLevel = /* @__PURE__ */ Reference("effect/Tracer/MinimumTraceLevel", {
  defaultValue: () => "All"
});
var TracerKey = "effect/Tracer";
var Tracer = /* @__PURE__ */ Reference(TracerKey, {
  fiberCached: true,
  defaultValue: () => make5({
    span: (options) => new NativeSpan(options)
  })
});

class NativeSpan {
  _tag = "Span";
  spanId;
  traceId = "native";
  sampled;
  name;
  parent;
  annotations;
  links;
  startTime;
  kind;
  status;
  attributes;
  events = [];
  constructor(options) {
    this.name = options.name;
    this.parent = options.parent;
    this.annotations = options.annotations;
    this.links = options.links;
    this.startTime = options.startTime;
    this.kind = options.kind;
    this.sampled = options.sampled;
    this.status = {
      _tag: "Started",
      startTime: options.startTime
    };
    this.attributes = new Map;
    this.traceId = getOrUndefined(options.parent)?.traceId ?? randomHex(32);
    this.spanId = randomHex(16);
  }
  end(endTime, exit) {
    this.status = {
      _tag: "Ended",
      endTime,
      exit,
      startTime: this.status.startTime
    };
  }
  attribute(key, value) {
    this.attributes.set(key, value);
  }
  event(name, startTime, attributes) {
    this.events.push([name, startTime, attributes ?? {}]);
  }
  addLinks(links) {
    this.links.push(...links);
  }
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/metric.js
var FiberRuntimeMetricsKey = "effect/observability/Metric/FiberRuntimeMetricsKey";

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/references.js
var CurrentStackFrame = /* @__PURE__ */ Reference("effect/References/CurrentStackFrame", {
  fiberCached: true,
  defaultValue: constUndefined
});
var TracerEnabled = /* @__PURE__ */ Reference("effect/References/TracerEnabled", {
  defaultValue: constTrue
});
var TracerTimingEnabled = /* @__PURE__ */ Reference("effect/References/TracerTimingEnabled", {
  defaultValue: constTrue
});
var TracerSpanAnnotations = /* @__PURE__ */ Reference("effect/References/TracerSpanAnnotations", {
  defaultValue: () => ({})
});
var TracerSpanLinks = /* @__PURE__ */ Reference("effect/References/TracerSpanLinks", {
  defaultValue: () => []
});
var CurrentLogLevel = /* @__PURE__ */ Reference("effect/References/CurrentLogLevel", {
  fiberCached: true,
  defaultValue: () => "Info"
});
var MinimumLogLevel = /* @__PURE__ */ Reference("effect/References/MinimumLogLevel", {
  fiberCached: true,
  defaultValue: () => "Info"
});

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/stackTraceLimit.js
var isStackTraceLimitWritable = () => {
  const desc = Object.getOwnPropertyDescriptor(Error, "stackTraceLimit");
  if (desc === undefined) {
    return Object.isExtensible(Error);
  }
  return Object.hasOwn(desc, "writable") ? desc.writable === true : desc.set !== undefined;
};
var canWriteStackTraceLimit = /* @__PURE__ */ isStackTraceLimitWritable();
var getStackTraceLimit = () => Error.stackTraceLimit;
var setStackTraceLimit = (value) => {
  if (canWriteStackTraceLimit) {
    Error.stackTraceLimit = value;
  }
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/tracer.js
var addSpanStackTrace = (options) => {
  if (options?.captureStackTrace === false) {
    return options;
  } else if (options?.captureStackTrace !== undefined && typeof options.captureStackTrace !== "boolean") {
    return options;
  }
  const limit = getStackTraceLimit();
  setStackTraceLimit(3);
  const traceError = new Error;
  setStackTraceLimit(limit);
  return {
    ...options,
    captureStackTrace: spanCleaner(() => traceError.stack)
  };
};
var makeStackCleaner = (line) => (stack) => {
  let cache;
  return () => {
    if (cache !== undefined)
      return cache;
    const trace = stack();
    if (!trace)
      return;
    const lines = trace.split(`
`);
    if (lines[line] !== undefined) {
      cache = lines[line].trim();
      return cache;
    }
  };
};
var spanCleaner = /* @__PURE__ */ makeStackCleaner(3);

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/effect.js
class Interrupt extends ReasonBase {
  fiberId;
  constructor(fiberId, annotations = constEmptyAnnotations) {
    super("Interrupt", annotations, "Interrupted");
    this.fiberId = fiberId;
  }
  toString() {
    return `Interrupt(${this.fiberId})`;
  }
  toJSON() {
    return {
      _tag: "Interrupt",
      fiberId: this.fiberId
    };
  }
  [symbol2](that) {
    return isInterruptReason(that) && this.fiberId === that.fiberId && this.annotations === that.annotations;
  }
  [symbol]() {
    return combine(string(`${this._tag}:${this.fiberId}`))(random(this.annotations));
  }
}
var causeInterrupt = (fiberId) => new CauseImpl([new Interrupt(fiberId)]);
var findError = (self) => {
  for (let i = 0;i < self.reasons.length; i++) {
    const reason = self.reasons[i];
    if (reason._tag === "Fail") {
      return succeed2(reason.error);
    }
  }
  return fail2(self);
};
var hasInterrupts = (self) => self.reasons.some(isInterruptReason);
var causeFilterInterruptors = (self) => {
  let interruptors;
  for (let i = 0;i < self.reasons.length; i++) {
    const f = self.reasons[i];
    if (f._tag !== "Interrupt")
      continue;
    interruptors ??= new Set;
    if (f.fiberId !== undefined) {
      interruptors.add(f.fiberId);
    }
  }
  return interruptors ? succeed2(interruptors) : fail2(self);
};
var causeCombine = /* @__PURE__ */ dual(2, (self, that) => {
  if (self.reasons.length === 0) {
    return that;
  } else if (that.reasons.length === 0) {
    return self;
  }
  const newCause = new CauseImpl(union(self.reasons, that.reasons));
  return equals(self, newCause) ? self : newCause;
});
var causeMap = /* @__PURE__ */ dual(2, (self, f) => {
  let hasFail = false;
  const failures = self.reasons.map((failure) => {
    if (isFailReason(failure)) {
      hasFail = true;
      return new Fail(f(failure.error), failure.annotations);
    }
    return failure;
  });
  return hasFail ? causeFromReasons(failures) : self;
});
var causePartition = (self) => {
  const obj = {
    Fail: [],
    Die: [],
    Interrupt: []
  };
  for (let i = 0;i < self.reasons.length; i++) {
    obj[self.reasons[i]._tag].push(self.reasons[i]);
  }
  return obj;
};
var causeSquash = (self) => {
  const partitioned = causePartition(self);
  if (partitioned.Fail.length > 0) {
    return partitioned.Fail[0].error;
  } else if (partitioned.Die.length > 0) {
    return partitioned.Die[0].defect;
  } else if (partitioned.Interrupt.length > 0) {
    return new globalThis.Error("All fibers interrupted without error");
  }
  return new globalThis.Error("Empty cause");
};
var FiberTypeId = "~effect/Fiber";
var fiberVariance = {
  _A: identity,
  _E: identity
};
var fiberIdStore = {
  id: 0
};
var getCurrentFiber = () => globalThis[currentFiberTypeId];

class FiberImpl {
  constructor(context, interruptible = true) {
    this[FiberTypeId] = fiberVariance;
    this.setContext(context);
    this.id = ++fiberIdStore.id;
    this.currentOpCount = 0;
    this.interruptible = interruptible;
    this._stack = [];
    this._observers = [];
    this._exit = undefined;
    this._children = undefined;
    this._interruptedCause = undefined;
    this._yielded = undefined;
    this._running = false;
    this._deferredInterrupt = false;
    this.runtimeMetrics?.recordFiberStart(this.context);
  }
  [FiberTypeId];
  id;
  interruptible;
  currentOpCount;
  _stack;
  _observers;
  _exit;
  _children;
  _interruptedCause;
  _yielded;
  _running;
  _deferredInterrupt;
  context;
  currentScheduler;
  currentTracerContext;
  currentSpan;
  currentLogLevel;
  minimumLogLevel;
  currentStackFrame;
  runtimeMetrics;
  maxOpsBeforeYield;
  currentPreventYield;
  _dispatcher = undefined;
  get currentDispatcher() {
    return this._dispatcher ??= this.currentScheduler.makeDispatcher();
  }
  getRef(ref) {
    return get(this.context, ref);
  }
  addObserver(cb) {
    if (this._exit) {
      cb(this._exit);
      return constVoid;
    }
    this._observers.push(cb);
    return () => {
      if (this._exit)
        return;
      const index = this._observers.indexOf(cb);
      if (index >= 0) {
        this._observers.splice(index, 1);
      }
    };
  }
  interruptUnsafe(fiberId, annotations) {
    if (this._exit) {
      return;
    }
    let cause = causeInterrupt(fiberId);
    if (this.currentStackFrame) {
      cause = causeAnnotate(cause, make3(StackTraceKey, this.currentStackFrame));
    }
    if (annotations) {
      cause = causeAnnotate(cause, annotations);
    }
    this._interruptedCause = this._interruptedCause ? causeCombine(this._interruptedCause, cause) : cause;
    if (this.interruptible) {
      if (this._running) {
        this._deferredInterrupt = true;
      } else {
        this.evaluate(failCause(this._interruptedCause));
      }
    }
  }
  pollUnsafe() {
    return this._exit;
  }
  evaluate(effect) {
    if (this._exit) {
      return;
    } else if (this._yielded !== undefined) {
      const yielded = this._yielded;
      this._yielded = undefined;
      yielded();
    }
    const exit = this.runLoop(effect);
    if (exit === Yield) {
      return;
    }
    const interruptChildren = fiberMiddleware.interruptChildren && fiberMiddleware.interruptChildren(this);
    if (interruptChildren !== undefined) {
      return this.evaluate(flatMap(interruptChildren, () => exit));
    }
    this._exit = exit;
    this.runtimeMetrics?.recordFiberEnd(this.context, this._exit);
    for (let i = 0;i < this._observers.length; i++) {
      this._observers[i](exit);
    }
    this._observers.length = 0;
    this._stack.length = 0;
    this._children = undefined;
    this.context = empty();
  }
  runLoop(effect) {
    const prevFiber = globalThis[currentFiberTypeId];
    globalThis[currentFiberTypeId] = this;
    const prevRunning = this._running;
    this._running = true;
    let yielding = false;
    let current = effect;
    this.currentOpCount = 0;
    try {
      while (true) {
        if (this._deferredInterrupt) {
          this._deferredInterrupt = false;
          current = failCause(this._interruptedCause);
        }
        this.currentOpCount++;
        if (!yielding && !this.currentPreventYield && this.currentScheduler.shouldYield(this)) {
          yielding = true;
          const prev = current;
          current = flatMap(yieldNow, () => prev);
        }
        current = this.currentTracerContext ? this.currentTracerContext(current, this) : current[evaluate](this);
        if (current === Yield) {
          const yielded = this._yielded;
          if (ExitTypeId in yielded) {
            this._deferredInterrupt = false;
            this._yielded = undefined;
            return yielded;
          } else if (this._deferredInterrupt) {
            this._yielded = undefined;
            yielded();
            continue;
          }
          return Yield;
        }
      }
    } catch (error) {
      if (!hasProperty(current, evaluate)) {
        return exitDie(`Fiber.runLoop: Not a valid effect: ${String(current)}`);
      }
      return this.runLoop(exitDie(error));
    } finally {
      this._running = prevRunning;
      globalThis[currentFiberTypeId] = prevFiber;
    }
  }
  getCont(symbol) {
    if (this._deferredInterrupt) {
      this._deferredInterrupt = false;
      return deferredInterruptCont;
    }
    while (true) {
      const op = this._stack.pop();
      if (!op)
        return;
      const cont = op[contAll] && op[contAll](this);
      if (cont) {
        cont[symbol] = cont;
        return cont;
      }
      if (op[symbol])
        return op;
    }
  }
  yieldWith(value) {
    this._yielded = value;
    return Yield;
  }
  children() {
    return this._children ??= new Set;
  }
  pipe() {
    return pipeArguments(this, arguments);
  }
  setContext(context) {
    const previous = this.context;
    this.context = context;
    if (previous !== undefined && hasSameCache(previous, context))
      return;
    const scheduler = this.getRef(Scheduler);
    if (scheduler !== this.currentScheduler) {
      this.currentScheduler = scheduler;
      this._dispatcher = undefined;
    }
    this.currentSpan = getOrUndefinedUnsafe(context, ParentSpanKey);
    this.currentLogLevel = this.getRef(CurrentLogLevel);
    this.minimumLogLevel = this.getRef(MinimumLogLevel);
    this.currentStackFrame = this.getRef(CurrentStackFrame);
    this.maxOpsBeforeYield = this.getRef(MaxOpsBeforeYield);
    this.currentPreventYield = this.getRef(PreventSchedulerYield);
    this.runtimeMetrics = getOrUndefinedUnsafe(context, FiberRuntimeMetricsKey);
    const currentTracer = getOrUndefinedUnsafe(context, TracerKey);
    this.currentTracerContext = currentTracer ? currentTracer["context"] : undefined;
  }
  get currentSpanLocal() {
    return this.currentSpan?._tag === "Span" ? this.currentSpan : undefined;
  }
}
var deferredInterruptCont = {
  [contA](_value, fiber) {
    return failCause(fiber._interruptedCause);
  },
  [contE](_cause, fiber) {
    return failCause(fiber._interruptedCause);
  }
};
var fiberMiddleware = {
  interruptChildren: undefined
};
var fiberStackAnnotations = (fiber) => {
  if (!fiber.currentStackFrame)
    return;
  const annotations = new Map;
  annotations.set(InterruptorStackTrace.key, fiber.currentStackFrame);
  return makeUnsafe(annotations);
};
var fiberInterruptChildren = (fiber) => {
  if (fiber._children === undefined || fiber._children.size === 0) {
    return;
  }
  return fiberInterruptAll(fiber._children);
};
var fiberAwait = (self) => {
  const impl = self;
  if (impl._exit)
    return succeed3(impl._exit);
  return callback((resume) => {
    if (impl._exit)
      return resume(succeed3(impl._exit));
    return sync(self.addObserver((exit) => resume(succeed3(exit))));
  });
};
var fiberAwaitAll = (self) => callback((resume) => {
  const iter = self[Symbol.iterator]();
  const exits = [];
  let cancel = undefined;
  function loop() {
    let result = iter.next();
    while (!result.done) {
      if (result.value._exit) {
        exits.push(result.value._exit);
        result = iter.next();
        continue;
      }
      cancel = result.value.addObserver((exit) => {
        exits.push(exit);
        loop();
      });
      return;
    }
    resume(succeed3(exits));
  }
  loop();
  return sync(() => cancel?.());
});
var fiberJoin = (self) => {
  const impl = self;
  if (impl._exit)
    return impl._exit;
  return callback((resume) => {
    if (impl._exit)
      return resume(impl._exit);
    return sync(self.addObserver(resume));
  });
};
var fiberInterrupt = (self) => withFiber((fiber) => fiberInterruptAs(self, fiber.id));
var fiberInterruptAs = /* @__PURE__ */ dual((args) => hasProperty(args[0], FiberTypeId), (self, fiberId, annotations) => withFiber((parent) => {
  let ann = fiberStackAnnotations(parent);
  ann = ann && annotations ? merge(ann, annotations) : ann ?? annotations;
  self.interruptUnsafe(fiberId, ann);
  return asVoid(fiberAwait(self));
}));
var fiberInterruptAll = (fibers) => withFiber((parent) => {
  const annotations = fiberStackAnnotations(parent);
  let fiberArr = empty2();
  for (const fiber of fibers) {
    fiber.interruptUnsafe(parent.id, annotations);
    fiberArr.push(fiber);
  }
  return asVoid(fiberAwaitAll(fiberArr));
});
var succeed3 = exitSucceed;
var failCause = exitFailCause;
var fail3 = exitFail;
var sync = /* @__PURE__ */ makePrimitive({
  op: "Sync",
  [evaluate](fiber) {
    const value = this[args]();
    const cont = fiber.getCont(contA);
    return cont ? cont[contA](value, fiber) : fiber.yieldWith(exitSucceed(value));
  }
});
var suspend = /* @__PURE__ */ makePrimitive({
  op: "Suspend",
  [evaluate](_fiber) {
    return this[args]();
  }
});
var fromResult = /* @__PURE__ */ match2({
  onFailure: fail3,
  onSuccess: succeed3
});
var yieldNowWith = /* @__PURE__ */ makePrimitive({
  op: "Yield",
  [evaluate](fiber) {
    let resumed = false;
    fiber.currentDispatcher.scheduleTask(() => {
      if (resumed)
        return;
      fiber.evaluate(exitVoid);
    }, this[args] ?? 0);
    return fiber.yieldWith(() => {
      resumed = true;
    });
  }
});
var yieldNow = /* @__PURE__ */ yieldNowWith(0);
var succeedNone = /* @__PURE__ */ succeed3(/* @__PURE__ */ none2());
var failCauseSync = (evaluate) => suspend(() => failCause(internalCall(evaluate)));
var die = (defect) => exitDie(defect);
var failSync = (error) => suspend(() => fail3(internalCall(error)));
var void_ = /* @__PURE__ */ succeed3(undefined);
var try_2 = (options) => {
  const evaluate = typeof options === "function" ? options : options.try;
  const catcher = typeof options === "function" ? (cause) => new UnknownError(cause, "An error occurred in Effect.try") : options.catch;
  return suspend(() => {
    try {
      return succeed3(internalCall(evaluate));
    } catch (err) {
      return fail3(internalCall(() => catcher(err)));
    }
  });
};
var promise = (evaluate) => callbackOptions(function(resume, signal) {
  internalCall(() => evaluate(signal)).then((a) => resume(succeed3(a)), (e) => resume(die(e)));
}, evaluate.length !== 0);
var tryPromise = (options) => {
  const f = typeof options === "function" ? options : options.try;
  const catcher = typeof options === "function" ? (cause) => new UnknownError(cause, "An error occurred in Effect.tryPromise") : options.catch;
  return callbackOptions(function(resume, signal) {
    const failWithCatch = (cause) => {
      try {
        resume(fail3(internalCall(() => catcher(cause))));
      } catch (err) {
        resume(die(err));
      }
    };
    try {
      internalCall(() => f(signal)).then((a) => resume(succeed3(a)), failWithCatch);
    } catch (err) {
      failWithCatch(err);
    }
  }, f.length !== 0);
};
var withFiberId = (f) => withFiber((fiber) => f(fiber.id));
var callbackOptions = /* @__PURE__ */ makePrimitive({
  op: "Async",
  single: false,
  [evaluate](fiber) {
    const register = internalCall(() => this[args][0].bind(fiber.currentScheduler));
    let resumed = false;
    let yielded = false;
    const controller = this[args][1] ? new AbortController : undefined;
    const onCancel = register((effect) => {
      if (resumed)
        return;
      resumed = true;
      if (yielded) {
        fiber.evaluate(effect);
      } else {
        yielded = effect;
      }
    }, controller?.signal);
    if (yielded !== false)
      return yielded;
    yielded = true;
    fiber._yielded = () => {
      resumed = true;
    };
    if (controller === undefined && onCancel === undefined) {
      return Yield;
    }
    fiber._stack.push(asyncFinalizer(() => {
      resumed = true;
      controller?.abort();
      return onCancel ?? exitVoid;
    }));
    return Yield;
  }
});
var asyncFinalizer = /* @__PURE__ */ makePrimitive({
  op: "AsyncFinalizer",
  [contAll](fiber) {
    if (fiber.interruptible) {
      fiber.interruptible = false;
      fiber._stack.push(setInterruptibleTrue);
    }
  },
  [contE](cause, _fiber) {
    return hasInterrupts(cause) ? flatMap(this[args](), () => failCause(cause)) : failCause(cause);
  }
});
var callback = (register) => callbackOptions(register, register.length >= 2);
var never = /* @__PURE__ */ callback(constVoid);
var gen = (...args) => suspend(() => fromIteratorUnsafe(args.length === 1 ? args[0]() : args[1].call(args[0].self)));
var fnUntraced = (body, ...pipeables) => {
  const fn = pipeables.length === 0 ? function() {
    return suspend(() => fromIteratorUnsafe(body.apply(this, arguments)));
  } : function() {
    let effect = suspend(() => fromIteratorUnsafe(body.apply(this, arguments)));
    for (let i = 0;i < pipeables.length; i++) {
      effect = pipeables[i](effect, ...arguments);
    }
    return effect;
  };
  return defineFunctionLength(body.length, fn);
};
var defineFunctionLength = (length, fn) => Object.defineProperty(fn, "length", {
  value: length,
  configurable: true
});
var fnStackCleaner = /* @__PURE__ */ makeStackCleaner(2);
var fn = function() {
  const nameFirst = typeof arguments[0] === "string";
  const name = nameFirst ? arguments[0] : "Effect.fn";
  const spanOptions = nameFirst ? arguments[1] : undefined;
  const prevLimit = getStackTraceLimit();
  setStackTraceLimit(2);
  const defError = new globalThis.Error;
  setStackTraceLimit(prevLimit);
  if (nameFirst) {
    return (body, ...pipeables) => makeFn(name, body, defError, pipeables, nameFirst, spanOptions);
  }
  return makeFn(name, arguments[0], defError, Array.prototype.slice.call(arguments, 1), nameFirst, spanOptions);
};
var makeFn = (name, bodyOrOptions, defError, pipeables, addSpan, spanOptions) => {
  const body = typeof bodyOrOptions === "function" ? bodyOrOptions : pipeables.shift().bind(bodyOrOptions.self);
  return defineFunctionLength(body.length, function(...args) {
    let result = suspend(() => {
      const iter = body.apply(this, arguments);
      return isEffect(iter) ? iter : fromIteratorUnsafe(iter);
    });
    for (let i = 0;i < pipeables.length; i++) {
      result = pipeables[i](result, ...args);
    }
    if (!isEffect(result)) {
      return result;
    }
    const prevLimit = getStackTraceLimit();
    setStackTraceLimit(2);
    const callError = new globalThis.Error;
    setStackTraceLimit(prevLimit);
    return updateService(addSpan ? useSpan(name, spanOptions, (span) => provideParentSpan(result, span)) : result, CurrentStackFrame, (prev) => ({
      name,
      stack: fnStackCleaner(() => callError.stack),
      parent: {
        name: `${name} (definition)`,
        stack: fnStackCleaner(() => defError.stack),
        parent: prev
      }
    }));
  });
};
var fnUntracedEager = (body, ...pipeables) => defineFunctionLength(body.length, pipeables.length === 0 ? function() {
  return fromIteratorEagerUnsafe(() => body.apply(this, arguments));
} : function() {
  let effect = fromIteratorEagerUnsafe(() => body.apply(this, arguments));
  for (const pipeable of pipeables) {
    effect = pipeable(effect);
  }
  return effect;
});
var fromIteratorEagerUnsafe = (evaluate) => {
  try {
    const iterator = evaluate();
    let value = undefined;
    while (true) {
      const state = iterator.next(value);
      if (state.done) {
        return succeed3(state.value);
      }
      const primitive = state.value;
      if (primitive && primitive._tag === "Success") {
        value = primitive.value;
        continue;
      } else if (primitive && primitive._tag === "Failure") {
        return state.value;
      } else {
        let isFirstExecution = true;
        return suspend(() => {
          if (isFirstExecution) {
            isFirstExecution = false;
            return flatMap(state.value, (value) => fromIteratorUnsafe(iterator, value));
          } else {
            return suspend(() => fromIteratorUnsafe(evaluate()));
          }
        });
      }
    }
  } catch (error) {
    return die(error);
  }
};
var fromIteratorUnsafe = /* @__PURE__ */ makePrimitive({
  op: "Iterator",
  single: false,
  [contA](value, fiber) {
    const iter = this[args][0];
    while (true) {
      const state = iter.next(value);
      if (state.done)
        return succeed3(state.value);
      if (!effectIsExit(state.value)) {
        fiber._stack.push(this);
        return state.value;
      } else if (state.value._tag === "Failure") {
        return state.value;
      }
      value = state.value.value;
    }
  },
  [evaluate](fiber) {
    return this[contA](this[args][1], fiber);
  }
});
var as = /* @__PURE__ */ dual(2, (self, value) => {
  const b = succeed3(value);
  return flatMap(self, (_) => b);
});
var asSome = (self) => map5(self, some2);
var andThen = /* @__PURE__ */ dual(2, (self, f) => flatMap(self, (a) => isEffect(f) ? f : internalCall(() => f(a))));
var tap = /* @__PURE__ */ dual(2, (self, f) => flatMap(self, (a) => as(isEffect(f) ? f : internalCall(() => f(a)), a)));
var asVoid = (self) => flatMap(self, (_) => exitVoid);
var raceAllFirst = (all, options) => withFiber((parent) => callback((resume) => {
  let done = false;
  const fibers = new Set;
  const onExit = (exit) => {
    done = true;
    resume(fibers.size === 0 ? exit : flatMap(uninterruptible(fiberInterruptAll(fibers)), () => exit));
  };
  let i = 0;
  for (const effect of all) {
    if (done)
      break;
    const index = i++;
    const fiber = forkUnsafe(parent, effect, true, true, false);
    fibers.add(fiber);
    fiber.addObserver((exit) => {
      fibers.delete(fiber);
      const isWinner = !done;
      onExit(exit);
      if (isWinner && options?.onWinner) {
        options.onWinner({
          fiber,
          index,
          parentFiber: parent
        });
      }
    });
  }
  return fiberInterruptAll(fibers);
}));
var raceFirst = /* @__PURE__ */ dual((args) => isEffect(args[1]), (self, that, options) => raceAllFirst([self, that], options));
var flatMap = /* @__PURE__ */ dual(2, (self, f) => {
  const onSuccess = Object.create(OnSuccessProto);
  onSuccess[args] = self;
  onSuccess[contA] = f.length !== 1 ? (a) => f(a) : f;
  return onSuccess;
});
var OnSuccessProto = /* @__PURE__ */ makePrimitiveProto({
  op: "OnSuccess",
  [evaluate](fiber) {
    fiber._stack.push(this);
    return this[args];
  }
});
var effectIsExit = (effect) => (ExitTypeId in effect);
var flatMapEager = /* @__PURE__ */ dual(2, (self, f) => {
  if (effectIsExit(self)) {
    return self._tag === "Success" ? f(self.value) : self;
  }
  return flatMap(self, f);
});
var flatten2 = (self) => flatMap(self, identity);
var map5 = /* @__PURE__ */ dual(2, (self, f) => flatMap(self, (a) => succeed3(internalCall(() => f(a)))));
var mapEager = /* @__PURE__ */ dual(2, (self, f) => effectIsExit(self) ? exitMap(self, f) : map5(self, f));
var mapErrorEager = /* @__PURE__ */ dual(2, (self, f) => effectIsExit(self) ? exitMapError(self, f) : mapError(self, f));
var exitInterrupt = (fiberId) => exitFailCause(causeInterrupt(fiberId));
var exitIsSuccess = (self) => self._tag === "Success";
var exitFilterCause = (self) => self._tag === "Failure" ? succeed2(self.cause) : fail2(self);
var exitVoid = /* @__PURE__ */ exitSucceed(undefined);
var exitMap = /* @__PURE__ */ dual(2, (self, f) => self._tag === "Success" ? exitSucceed(f(self.value)) : self);
var exitMapError = /* @__PURE__ */ dual(2, (self, f) => {
  if (self._tag === "Success")
    return self;
  const error = findError(self.cause);
  if (isFailure2(error))
    return self;
  return exitFail(f(error.success));
});
var exitZipRight = /* @__PURE__ */ dual(2, (self, that) => exitIsSuccess(self) ? that : self);
var exitAsVoidAll = (exits) => {
  const failures = [];
  for (const exit of exits) {
    if (exit._tag === "Failure") {
      failures.push(...exit.cause.reasons);
    }
  }
  return failures.length === 0 ? exitVoid : exitFailCause(causeFromReasons(failures));
};
var updateContext = /* @__PURE__ */ dual(2, (self, f) => withFiber((fiber) => {
  const prevContext = fiber.context;
  const nextContext = f(prevContext);
  if (prevContext === nextContext)
    return self;
  fiber.setContext(nextContext);
  return onExitPrimitive(self, () => {
    fiber.setContext(prevContext);
    return;
  });
}));
var updateService = /* @__PURE__ */ dual(3, (self, service, f) => updateContext(self, (s) => {
  const prev = getUnsafe(s, service);
  const next = f(prev);
  if (prev === next)
    return s;
  return add(s, service, next);
}));
var context = () => getContext;
var getContext = /* @__PURE__ */ withFiber((fiber) => succeed3(fiber.context));
var contextWith = (f) => withFiber((fiber) => f(fiber.context));
var provideContext = /* @__PURE__ */ dual(2, (self, context) => {
  if (effectIsExit(self))
    return self;
  return updateContext(self, merge(context));
});
var provideService = function() {
  if (arguments.length === 1) {
    return dual(2, (self, impl) => provideServiceImpl(self, arguments[0], impl));
  }
  return dual(3, (self, service, impl) => provideServiceImpl(self, service, impl)).apply(this, arguments);
};
var provideServiceImpl = (self, service, implementation) => updateContext(self, add(service, implementation));
var forever = /* @__PURE__ */ dual((args) => isEffect(args[0]), (self, options) => whileLoop({
  while: constTrue,
  body: constant(options?.disableYield ? self : flatMap(self, (_) => yieldNow)),
  step: constVoid
}));
var catchCause = /* @__PURE__ */ dual(2, (self, f) => {
  const onFailure = Object.create(OnFailureProto);
  onFailure[args] = self;
  onFailure[contE] = f.length !== 1 ? (cause) => f(cause) : f;
  return onFailure;
});
var OnFailureProto = /* @__PURE__ */ makePrimitiveProto({
  op: "OnFailure",
  [evaluate](fiber) {
    fiber._stack.push(this);
    return this[args];
  }
});
var catchCauseFilter = /* @__PURE__ */ dual(3, (self, filter, f) => catchCause(self, (cause) => {
  const eb = filter(cause);
  return isFailure2(eb) ? failCause(eb.failure) : internalCall(() => f(eb.success, cause));
}));
var catch_ = /* @__PURE__ */ dual(2, (self, f) => catchCauseFilter(self, findError, (e) => f(e)));
var mapError = /* @__PURE__ */ dual(2, (self, f) => catch_(self, (error) => failSync(() => f(error))));
var result = (self) => matchEager(self, {
  onFailure: fail2,
  onSuccess: succeed2
});
var matchCauseEffect = /* @__PURE__ */ dual(2, (self, options) => {
  const primitive = Object.create(OnSuccessAndFailureProto);
  primitive[args] = self;
  primitive[contA] = options.onSuccess.length !== 1 ? (a) => options.onSuccess(a) : options.onSuccess;
  primitive[contE] = options.onFailure.length !== 1 ? (cause) => options.onFailure(cause) : options.onFailure;
  return primitive;
});
var OnSuccessAndFailureProto = /* @__PURE__ */ makePrimitiveProto({
  op: "OnSuccessAndFailure",
  [evaluate](fiber) {
    fiber._stack.push(this);
    return this[args];
  }
});
var matchEffect = /* @__PURE__ */ dual(2, (self, options) => matchCauseEffect(self, {
  onFailure: (cause) => {
    const fail = cause.reasons.find(isFailReason);
    return fail ? internalCall(() => options.onFailure(fail.error)) : failCause(cause);
  },
  onSuccess: options.onSuccess
}));
var match4 = /* @__PURE__ */ dual(2, (self, options) => matchEffect(self, {
  onFailure: (error) => sync(() => options.onFailure(error)),
  onSuccess: (value) => sync(() => options.onSuccess(value))
}));
var matchEager = /* @__PURE__ */ dual(2, (self, options) => {
  if (effectIsExit(self)) {
    if (self._tag === "Success")
      return exitSucceed(options.onSuccess(self.value));
    const error = findError(self.cause);
    if (isFailure2(error))
      return self;
    return exitSucceed(options.onFailure(error.success));
  }
  return match4(self, options);
});
var exit = (self) => effectIsExit(self) ? exitSucceed(self) : exitPrimitive(self);
var exitPrimitive = /* @__PURE__ */ makePrimitive({
  op: "Exit",
  [evaluate](fiber) {
    fiber._stack.push(this);
    return this[args];
  },
  [contA](value, _, exit) {
    return succeed3(exit ?? exitSucceed(value));
  },
  [contE](cause, _, exit) {
    return succeed3(exit ?? exitFailCause(cause));
  }
});
var timeoutOrElse = /* @__PURE__ */ dual(2, (self, options) => raceFirst(self, flatMap(sleep(options.duration), options.orElse)));
var ScopeTypeId = "~effect/Scope";
var ScopeCloseableTypeId = "~effect/Scope/Closeable";
var scopeTag = /* @__PURE__ */ Service("effect/Scope");
var scopeClose = (self, exit_) => suspend(() => scopeCloseUnsafe(self, exit_) ?? void_);
var scopeCloseUnsafe = (self, exit_) => {
  if (self.state._tag === "Closed")
    return;
  const closed = {
    _tag: "Closed",
    exit: exit_
  };
  if (self.state._tag === "Empty") {
    self.state = closed;
    return;
  }
  const state = self.state;
  self.state = closed;
  if (state.finalizer !== undefined) {
    return state.finalizer(exit_);
  }
  const finalizers = state.finalizers;
  if (finalizers === undefined || finalizers.size === 0) {
    return;
  } else if (finalizers.size === 1) {
    return finalizers.values().next().value(exit_);
  }
  return scopeCloseFinalizers(self, finalizers, exit_);
};
var combineFinalizerCause = (exit_, finalizer) => exitIsSuccess(exit_) ? finalizer : catchCause(finalizer, (cause) => failCause(causeCombine(exit_.cause, cause)));
var scopeCloseFinalizers = /* @__PURE__ */ fnUntraced(function* (self, finalizers, exit_) {
  let exits = [];
  const fibers = [];
  const arr = Array.from(finalizers.values());
  const parent = getCurrentFiber();
  for (let i = arr.length - 1;i >= 0; i--) {
    const finalizer = arr[i];
    if (self.strategy === "sequential") {
      exits.push(yield* exit(finalizer(exit_)));
    } else {
      fibers.push(forkUnsafe(parent, finalizer(exit_), true, true, "inherit"));
    }
  }
  if (fibers.length > 0) {
    exits = yield* fiberAwaitAll(fibers);
  }
  return yield* exitAsVoidAll(exits);
});
var scopeForkUnsafe = (scope, finalizerStrategy) => {
  const newScope = scopeMakeUnsafe(finalizerStrategy);
  if (scope.state._tag === "Closed") {
    newScope.state = scope.state;
    return newScope;
  }
  const key = {};
  scopeAddFinalizerUnsafe(scope, key, (exit) => scopeClose(newScope, exit));
  scopeAddFinalizerUnsafe(newScope, key, (_) => sync(() => scopeRemoveFinalizerUnsafe(scope, key)));
  return newScope;
};
var scopeAddFinalizerExit = (scope, finalizer) => {
  return suspend(() => {
    if (scope.state._tag === "Closed") {
      return finalizer(scope.state.exit);
    }
    scopeAddFinalizerUnsafe(scope, {}, finalizer);
    return void_;
  });
};
var scopeAddFinalizer = (scope, finalizer) => scopeAddFinalizerExit(scope, constant(finalizer));
var scopeAddFinalizerUnsafe = (scope, key, finalizer) => {
  if (scope.state._tag === "Empty") {
    scope.state = {
      _tag: "Open",
      finalizerKey: key,
      finalizer,
      finalizers: undefined
    };
  } else if (scope.state._tag === "Open") {
    const state = scope.state;
    if (state.finalizer !== undefined) {
      state.finalizers = new Map([[state.finalizerKey, state.finalizer]]);
      state.finalizerKey = undefined;
      state.finalizer = undefined;
      state.finalizers.set(key, finalizer);
    } else if (state.finalizers === undefined) {
      state.finalizerKey = key;
      state.finalizer = finalizer;
    } else {
      state.finalizers.set(key, finalizer);
    }
  }
};
var scopeRemoveFinalizerUnsafe = (scope, key) => {
  if (scope.state._tag === "Open") {
    const state = scope.state;
    if (state.finalizerKey === key) {
      state.finalizerKey = undefined;
      state.finalizer = undefined;
    } else if (state.finalizers !== undefined) {
      state.finalizers.delete(key);
    }
  }
};
var scopeFinalizerCountUnsafe = (scope) => scope.state._tag !== "Open" ? 0 : scope.state.finalizer !== undefined ? 1 : scope.state.finalizers?.size ?? 0;
var scopeMakeUnsafe = (finalizerStrategy = "sequential") => ({
  [ScopeCloseableTypeId]: ScopeCloseableTypeId,
  [ScopeTypeId]: ScopeTypeId,
  strategy: finalizerStrategy,
  state: constScopeEmpty
});
var constScopeEmpty = {
  _tag: "Empty"
};
var scope = scopeTag;
var provideScope = /* @__PURE__ */ provideService(scopeTag);
var acquireRelease = (acquire, release, options) => contextWith((context) => uninterruptibleMask((restore) => flatMap(scope, (scope) => tap(options?.interruptible ? restore(acquire) : acquire, (a) => scopeAddFinalizerExit(scope, (exit) => provideContext(release(a, exit), context))))));
var onExitPrimitive = /* @__PURE__ */ makePrimitive({
  op: "OnExit",
  single: false,
  [evaluate](fiber) {
    fiber._stack.push(this);
    return this[args][0];
  },
  [contAll](fiber) {
    if (fiber.interruptible && this[args][2] !== true) {
      fiber._stack.push(setInterruptibleTrue);
      fiber.interruptible = false;
    }
  },
  [contA](value, _, exit) {
    exit ??= exitSucceed(value);
    const eff = this[args][1](exit);
    return eff ? flatMap(eff, (_) => exit) : exit;
  },
  [contE](cause, _, exit) {
    exit ??= exitFailCause(cause);
    const eff = this[args][1](exit);
    return eff ? flatMap(combineFinalizerCause(exit, eff), (_) => exit) : exit;
  }
});
var onExit = /* @__PURE__ */ dual(2, onExitPrimitive);
var onExitFilter = /* @__PURE__ */ dual(3, (self, filter, f) => onExit(self, (exit) => {
  const b = filter(exit);
  return isFailure2(b) ? void_ : f(b.success, exit);
}));
var onError = /* @__PURE__ */ dual(2, (self, f) => onExitFilter(self, exitFilterCause, f));
var onErrorFilter = /* @__PURE__ */ dual(3, (self, filter, f) => onExit(self, (exit) => {
  if (exit._tag !== "Failure") {
    return void_;
  }
  const result = filter(exit.cause);
  return isFailure2(result) ? void_ : f(result.success, exit.cause);
}));
var onInterrupt = /* @__PURE__ */ dual(2, (self, finalizer) => onErrorFilter(causeFilterInterruptors, finalizer)(self));
var cachedInvalidateWithTTL = /* @__PURE__ */ dual(2, (self, ttl) => sync(() => {
  const ttlMillis = toMillis(fromInputUnsafe(ttl));
  const isFinite = Number.isFinite(ttlMillis);
  const latch = makeLatchUnsafe(false);
  let expiresAt = 0;
  let running = false;
  let exit;
  const wait = flatMap(latch.await, () => exit);
  return [withFiber((fiber) => {
    const clock = fiber.getRef(ClockRef);
    const now = isFinite ? clock.currentTimeMillisUnsafe() : 0;
    if (running || now < expiresAt)
      return exit ?? wait;
    running = true;
    latch.closeUnsafe();
    exit = undefined;
    return onExit(self, (exit_) => sync(() => {
      running = false;
      expiresAt = clock.currentTimeMillisUnsafe() + ttlMillis;
      exit = exit_;
      latch.openUnsafe();
    }));
  }), sync(() => {
    expiresAt = 0;
    latch.closeUnsafe();
    exit = undefined;
  })];
}));
var cachedWithTTL = /* @__PURE__ */ dual(2, (self, timeToLive) => map5(cachedInvalidateWithTTL(self, timeToLive), (tuple) => tuple[0]));
var cached = (self) => cachedWithTTL(self, infinity);
var uninterruptible = (self) => withFiber((fiber) => {
  if (!fiber.interruptible)
    return self;
  fiber.interruptible = false;
  fiber._stack.push(setInterruptibleTrue);
  return self;
});
var setInterruptible = /* @__PURE__ */ makePrimitive({
  op: "SetInterruptible",
  [contAll](fiber) {
    fiber.interruptible = this[args];
    if (fiber._interruptedCause && fiber.interruptible) {
      return () => failCause(fiber._interruptedCause);
    }
  }
});
var setInterruptibleTrue = /* @__PURE__ */ setInterruptible(true);
var setInterruptibleFalse = /* @__PURE__ */ setInterruptible(false);
var setFiberInterruptible = (fiber) => {
  fiber.interruptible = true;
  fiber._stack.push(setInterruptibleFalse);
  if (fiber._interruptedCause)
    return failCause(fiber._interruptedCause);
};
var interruptible = (self) => withFiber((fiber) => {
  if (fiber.interruptible)
    return self;
  return setFiberInterruptible(fiber) ?? self;
});
var uninterruptibleMask = (f) => withFiber((fiber) => {
  if (!fiber.interruptible)
    return f(identity);
  fiber.interruptible = false;
  fiber._stack.push(setInterruptibleTrue);
  return f(interruptible);
});
var all = (arg, options) => {
  if (isIterable(arg)) {
    return options?.mode === "result" ? forEach(arg, result, options) : forEach(arg, identity, options);
  } else if (options?.discard) {
    return options.mode === "result" ? forEach(Object.values(arg), result, options) : forEach(Object.values(arg), identity, options);
  }
  return suspend(() => {
    const out = {};
    return as(forEach(Object.entries(arg), ([key, effect]) => map5(options?.mode === "result" ? result(effect) : effect, (value) => {
      assignProperty(out, key, value);
    }), {
      discard: true,
      concurrency: options?.concurrency
    }), out);
  });
};
var whileLoop = /* @__PURE__ */ makePrimitive({
  op: "While",
  [contA](value, fiber) {
    this[args].step(value);
    if (this[args].while()) {
      fiber._stack.push(this);
      return this[args].body();
    }
    return exitVoid;
  },
  [evaluate](fiber) {
    if (this[args].while()) {
      fiber._stack.push(this);
      return this[args].body();
    }
    return exitVoid;
  }
});
var forEach = /* @__PURE__ */ dual((args) => typeof args[1] === "function", (iterable, f, options) => suspend(() => {
  const concurrencyOption = options?.concurrency ?? 1;
  const concurrency = concurrencyOption === "unbounded" ? Number.POSITIVE_INFINITY : Math.max(1, concurrencyOption);
  if (concurrency === 1) {
    return forEachSequential(iterable, f, options);
  }
  const items = fromIterable(iterable);
  let length = items.length;
  if (length === 0) {
    return options?.discard ? void_ : succeed3([]);
  }
  const out = options?.discard ? undefined : new Array(length);
  const eff = forEachConcurrent({
    f,
    out
  }, items, {
    concurrency
  });
  return eff ? as(eff, out) : succeed3(out);
}));
var forEachSequential = (iterable, f, options) => suspend(() => {
  const out = options?.discard ? undefined : [];
  const iterator = iterable[Symbol.iterator]();
  let state = iterator.next();
  let index = 0;
  return as(whileLoop({
    while: () => !state.done,
    body: () => f(state.value, index++),
    step: (b) => {
      if (out)
        out.push(b);
      state = iterator.next();
    }
  }), out);
});
var iterateEagerImpl = (options) => {
  const onItem = options.onItem;
  const step = options.step;
  const runSequential = (state, items, index, end) => {
    for (;index < end; index++) {
      const item = items[index];
      const effect = onItem(state, item, index);
      if (!effectIsExit(effect)) {
        return flatMap(exit(effect), (itemExit) => step(state, item, itemExit, index) ?? runSequential(state, items, index + 1, end) ?? void_);
      }
      const terminal = step(state, item, effect, index);
      if (terminal)
        return terminal._tag === "Failure" ? terminal : undefined;
    }
  };
  return (state, items, opts) => {
    let index = 0;
    const end = opts?.end ?? items.length;
    const concurrency = opts?.concurrency ?? 1;
    if (concurrency === 1) {
      return runSequential(state, items, 0, end);
    }
    const orderedStep = opts?.orderedStep === true;
    let done = false;
    let parentFiber;
    let fibers;
    let resume;
    let interrupted = false;
    let terminal;
    let effect;
    let nextIndex = index;
    const exits = orderedStep ? new Array(end) : undefined;
    const failDefect = (error) => {
      const defect = exitDie(error);
      terminal = defect;
      done = true;
      interrupted = true;
      return fibers && fibers.size > 0 ? flatMap(uninterruptible(fiberInterruptAll(Array.from(fibers))), () => defect) : defect;
    };
    const runStep = (item, exit, currentIndex) => {
      if (!orderedStep)
        return step(state, item, exit, currentIndex);
      if (terminal)
        return terminal;
      exits[currentIndex] = exit;
      while (nextIndex < end) {
        const nextExit = exits[nextIndex];
        if (nextExit === undefined)
          return;
        exits[nextIndex] = undefined;
        const index = nextIndex++;
        const result = step(state, items[index], nextExit, index);
        if (result)
          return result;
      }
    };
    const go = () => {
      let paused = false;
      for (;!terminal && index < end; index++) {
        const item = items[index];
        const eff = effect ?? onItem(state, item, index);
        if (effectIsExit(eff)) {
          terminal = runStep(item, eff, index);
          if (terminal)
            break;
        } else if (!parentFiber) {
          return callback((cb) => {
            parentFiber = getCurrentFiber();
            fibers = new Set;
            effect = eff;
            resume = cb;
            let result;
            try {
              result = go();
            } catch (error) {
              return cb(failDefect(error));
            }
            if (result)
              return cb(result);
            return suspend(() => {
              terminal = exitVoid;
              interrupted = true;
              return fibers ? fiberInterruptAll(fibers) : void_;
            });
          });
        } else {
          effect = undefined;
          const fiber = forkUnsafe(parentFiber, eff, true, true, "inherit");
          if (fiber._exit) {
            terminal = runStep(item, fiber._exit, index);
            if (terminal)
              break;
            continue;
          }
          fibers.add(fiber);
          const currentIndex = index;
          fiber.addObserver((exit) => {
            fibers.delete(fiber);
            try {
              if (terminal) {
                if (!interrupted && exit._tag === "Failure") {
                  for (const reason of exit.cause.reasons) {
                    if (reason._tag === "Interrupt")
                      continue;
                    else if (terminal._tag === "Failure") {
                      terminal.cause.reasons.push(reason);
                    } else {
                      terminal = exitFailCause(causeFromReasons([reason]));
                    }
                  }
                }
              } else {
                const result = runStep(item, exit, currentIndex);
                if (result) {
                  terminal = result._tag === "Failure" ? exitFailCause(causeFromReasons(result.cause.reasons.slice())) : result;
                  go();
                }
              }
              if (paused) {
                const eff = go();
                if (eff)
                  resume(eff);
              } else if (done && fibers.size === 0) {
                resume(terminal ?? void_);
              }
            } catch (error) {
              resume(failDefect(error));
            }
          });
          if (fibers.size < concurrency)
            continue;
          paused = true;
          index++;
          return;
        }
      }
      done = true;
      if (terminal) {
        if (fibers && fibers.size > 0) {
          const annotations = fiberStackAnnotations(parentFiber);
          fibers.forEach((f) => f.interruptUnsafe(parentFiber.id, annotations));
          return;
        }
        if (resume || terminal._tag === "Failure") {
          return terminal;
        }
      } else if (resume) {
        if (!fibers) {
          return exitVoid;
        } else if (fibers.size === 0) {
          resume(void_);
        }
      }
    };
    return go();
  };
};
var iterateEager = () => iterateEagerImpl;
var forEachConcurrent = /* @__PURE__ */ iterateEagerImpl({
  onItem(state, item, index) {
    return state.f(item, index);
  },
  step(state, _, exit, index) {
    if (exit._tag === "Failure")
      return exit;
    else if (state.out) {
      state.out[index] = exit.value;
    }
  }
});
var forkChild = /* @__PURE__ */ dual((args) => isEffect(args[0]), (self, options) => withFiber((fiber) => {
  interruptChildrenPatch();
  return succeed3(forkUnsafe(fiber, self, options?.startImmediately, false, options?.uninterruptible ?? false));
}));
var forkUnsafe = (parent, effect, immediate = false, daemon = false, uninterruptible = false) => {
  const parentRuntime = parent;
  const interruptible = uninterruptible === "inherit" ? parentRuntime.interruptible : !uninterruptible;
  const child = new FiberImpl(parentRuntime.context, interruptible);
  if (immediate) {
    child.evaluate(effect);
  } else {
    parentRuntime.currentDispatcher.scheduleTask(() => child.evaluate(effect), 0);
  }
  if (!daemon && !child._exit) {
    parentRuntime.children().add(child);
    child.addObserver(() => parentRuntime._children.delete(child));
  }
  return child;
};
var forkIn = /* @__PURE__ */ dual((args) => isEffect(args[0]), (self, scope, options) => withFiber((parent) => {
  const fiber = forkUnsafe(parent, self, options?.startImmediately, true, options?.uninterruptible);
  if (!fiber._exit) {
    if (scope.state._tag !== "Closed") {
      const key = {};
      const finalizer = () => withFiberId((interruptor) => interruptor === fiber.id ? void_ : fiberInterrupt(fiber));
      scopeAddFinalizerUnsafe(scope, key, finalizer);
      fiber.addObserver(() => scopeRemoveFinalizerUnsafe(scope, key));
    } else {
      fiber.interruptUnsafe(parent.id, fiberStackAnnotations(parent));
    }
  }
  return succeed3(fiber);
}));
var runForkWith = (context) => (effect, options) => {
  const fiber = new FiberImpl(options?.scheduler ? add(context, Scheduler, options.scheduler) : context, options?.uninterruptible !== true);
  fiber.evaluate(effect);
  if (fiber._exit)
    return fiber;
  if (options?.signal) {
    if (options.signal.aborted) {
      fiber.interruptUnsafe();
    } else {
      const abort = () => fiber.interruptUnsafe();
      options.signal.addEventListener("abort", abort, {
        once: true
      });
      fiber.addObserver(() => options.signal.removeEventListener("abort", abort));
    }
  }
  if (options?.onFiberStart) {
    options.onFiberStart(fiber);
  }
  return fiber;
};
var fiberRunIn = /* @__PURE__ */ dual(2, (self, scope) => {
  if (self._exit) {
    return self;
  } else if (scope.state._tag === "Closed") {
    self.interruptUnsafe(self.id);
    return self;
  }
  const key = {};
  scopeAddFinalizerUnsafe(scope, key, () => fiberInterrupt(self));
  self.addObserver(() => scopeRemoveFinalizerUnsafe(scope, key));
  return self;
});
var runFork = /* @__PURE__ */ runForkWith(/* @__PURE__ */ empty());
var runPromiseExitWith = (context) => {
  const runFork = runForkWith(context);
  return (effect, options) => {
    const fiber = runFork(effect, options);
    return new Promise((resolve) => {
      fiber.addObserver((exit) => resolve(exit));
    });
  };
};
var runPromiseWith = (context) => {
  const runPromiseExit = runPromiseExitWith(context);
  return (effect, options) => runPromiseExit(effect, options).then((exit) => {
    if (exit._tag === "Failure") {
      throw causeSquash(exit.cause);
    }
    return exit.value;
  });
};
var runPromise = /* @__PURE__ */ runPromiseWith(/* @__PURE__ */ empty());
var runSyncExitWith = (context) => {
  const runFork = runForkWith(context);
  return (effect) => {
    if (effectIsExit(effect))
      return effect;
    const scheduler = new MixedScheduler("sync");
    const fiber = runFork(effect, {
      scheduler
    });
    fiber._dispatcher?.flush();
    return fiber._exit ?? exitDie(new AsyncFiberError(fiber));
  };
};
var runSyncExit = /* @__PURE__ */ runSyncExitWith(/* @__PURE__ */ empty());
var runSyncWith = (context) => {
  const runSyncExit = runSyncExitWith(context);
  return (effect) => {
    const exit = runSyncExit(effect);
    if (exit._tag === "Failure")
      throw causeSquash(exit.cause);
    return exit.value;
  };
};
var runSync = /* @__PURE__ */ runSyncWith(/* @__PURE__ */ empty());
var succeedTrue = /* @__PURE__ */ succeed3(true);
var succeedFalse = /* @__PURE__ */ succeed3(false);

class Latch {
  waiters = [];
  scheduled = undefined;
  _isOpen;
  constructor(isOpen) {
    this._isOpen = isOpen;
  }
  scheduleUnsafe(fiber) {
    if (this.waiters.length === 0) {
      return succeedTrue;
    }
    if (this.scheduled === undefined) {
      this.scheduled = this.waiters;
      fiber.currentDispatcher.scheduleTask(this.flushScheduled, 0);
    } else {
      for (let i = 0;i < this.waiters.length; i++) {
        this.scheduled.push(this.waiters[i]);
      }
    }
    this.waiters = [];
    return succeedTrue;
  }
  flushScheduled = () => {
    if (this.scheduled === undefined)
      return;
    const waiters = this.scheduled;
    this.scheduled = undefined;
    for (let i = 0;i < waiters.length; i++) {
      waiters[i](exitVoid);
    }
  };
  flushWaiters() {
    const waiters = this.waiters;
    this.waiters = [];
    this.flushScheduled();
    for (let i = 0;i < waiters.length; i++) {
      waiters[i](exitVoid);
    }
  }
  open = /* @__PURE__ */ withFiber((fiber) => {
    if (this._isOpen)
      return succeedFalse;
    this._isOpen = true;
    return this.scheduleUnsafe(fiber);
  });
  release = /* @__PURE__ */ withFiber((fiber) => this._isOpen ? succeedFalse : this.scheduleUnsafe(fiber));
  openUnsafe() {
    if (this._isOpen)
      return false;
    this._isOpen = true;
    this.flushWaiters();
    return true;
  }
  await = /* @__PURE__ */ callback((resume) => {
    if (this._isOpen) {
      return resume(void_);
    }
    this.waiters.push(resume);
    return sync(() => {
      let index = this.waiters.indexOf(resume);
      if (index !== -1) {
        this.waiters.splice(index, 1);
      } else if (this.scheduled !== undefined) {
        index = this.scheduled.indexOf(resume);
        if (index !== -1) {
          this.scheduled.splice(index, 1);
        }
      }
    });
  });
  closeUnsafe() {
    if (!this._isOpen)
      return false;
    this._isOpen = false;
    return true;
  }
  close = /* @__PURE__ */ sync(() => this.closeUnsafe());
  whenOpen = (self) => flatMap(this.await, () => self);
  isOpen() {
    return this._isOpen;
  }
}
var makeLatchUnsafe = (open) => new Latch(open ?? false);
var makeLatch = (open) => sync(() => makeLatchUnsafe(open));
var bigint02 = /* @__PURE__ */ BigInt(0);
var NoopSpanProto = {
  _tag: "Span",
  spanId: "noop",
  traceId: "noop",
  sampled: false,
  status: {
    _tag: "Ended",
    startTime: bigint02,
    endTime: bigint02,
    exit: exitVoid
  },
  attributes: /* @__PURE__ */ new Map,
  links: [],
  kind: "internal",
  attribute() {},
  event() {},
  end() {},
  addLinks() {}
};
var noopSpan = (options) => Object.assign(Object.create(NoopSpanProto), options);
var filterDisablePropagation = (span) => {
  if (!span)
    return none2();
  return get(span.annotations, DisablePropagation) ? span._tag === "Span" ? filterDisablePropagation(getOrUndefined(span.parent)) : none2() : some2(span);
};
var makeSpanUnsafe = (fiber, name, options) => {
  const disablePropagation = !fiber.getRef(TracerEnabled) || options?.annotations && get(options.annotations, DisablePropagation);
  const parent = options?.parent !== undefined ? some2(options.parent) : options?.root ? none2() : filterDisablePropagation(fiber.currentSpan);
  let span;
  if (disablePropagation) {
    span = noopSpan({
      name,
      parent,
      annotations: add(options?.annotations ?? empty(), DisablePropagation, true)
    });
  } else {
    const tracer = fiber.getRef(Tracer);
    const clock = fiber.getRef(ClockRef);
    const timingEnabled = fiber.getRef(TracerTimingEnabled);
    const annotationsFromEnv = fiber.getRef(TracerSpanAnnotations);
    const linksFromEnv = fiber.getRef(TracerSpanLinks);
    const level = options?.level ?? fiber.getRef(CurrentTraceLevel);
    const links = options?.links !== undefined ? [...linksFromEnv, ...options.links] : linksFromEnv.length === 0 ? [] : linksFromEnv.slice();
    span = tracer.span({
      name,
      parent,
      annotations: options?.annotations ?? empty(),
      links,
      startTime: timingEnabled ? clock.currentTimeNanosUnsafe() : BigInt(0),
      kind: options?.kind ?? "internal",
      root: options?.root ?? isNone2(parent),
      sampled: options?.sampled ?? (isSome2(parent) && parent.value.sampled === false ? false : !isLogLevelGreaterThan(fiber.getRef(MinimumTraceLevel), level))
    });
    for (const key in annotationsFromEnv) {
      span.attribute(key, annotationsFromEnv[key]);
    }
    if (options?.attributes !== undefined) {
      for (const key in options.attributes) {
        span.attribute(key, options.attributes[key]);
      }
    }
  }
  return span;
};
var provideSpanStackFrame = (name, stack) => {
  stack = typeof stack === "function" ? stack : constUndefined;
  return updateService(CurrentStackFrame, (parent) => ({
    name,
    stack,
    parent
  }));
};
var endSpan = (span, exit, clock, timingEnabled) => sync(() => {
  if (span.status._tag === "Ended")
    return;
  span.end(timingEnabled ? clock.currentTimeNanosUnsafe() : bigint02, exit);
});
var useSpan = (name, ...args) => {
  const options = args.length === 1 ? undefined : args[0];
  const evaluate = args[args.length - 1];
  return withFiber((fiber) => {
    const span = makeSpanUnsafe(fiber, name, options);
    const clock = fiber.getRef(ClockRef);
    const timingEnabled = fiber.getRef(TracerTimingEnabled);
    return onExit(internalCall(() => evaluate(span)), (exit) => endSpan(span, exit, clock, timingEnabled));
  });
};
var provideParentSpan = /* @__PURE__ */ provideService(ParentSpan);
var withParentSpan = function() {
  const dataFirst = isEffect(arguments[0]);
  const span = dataFirst ? arguments[1] : arguments[0];
  let options = dataFirst ? arguments[2] : arguments[1];
  let provideStackFrame = identity;
  if (span._tag === "Span") {
    options = addSpanStackTrace(options);
    provideStackFrame = provideSpanStackFrame(span.name, options?.captureStackTrace);
  }
  if (dataFirst) {
    return provideParentSpan(provideStackFrame(arguments[0]), span);
  }
  return (self) => provideParentSpan(provideStackFrame(self), span);
};
var withSpan = function() {
  const dataFirst = typeof arguments[0] !== "string";
  const name = dataFirst ? arguments[1] : arguments[0];
  const traceOptions = addSpanStackTrace(arguments[2]);
  if (dataFirst) {
    const self = arguments[0];
    return useSpan(name, arguments[2], (span) => withParentSpan(self, span, traceOptions));
  }
  const fnArg = typeof arguments[1] === "function" ? arguments[1] : undefined;
  const options = fnArg ? undefined : arguments[1];
  return (self, ...args) => useSpan(name, fnArg ? fnArg(...args) : options, (span) => withParentSpan(self, span, traceOptions));
};
var ClockRef = /* @__PURE__ */ Reference("effect/Clock", {
  defaultValue: () => new ClockImpl
});
var MAX_TIMER_MILLIS = 2 ** 31 - 1;

class ClockImpl {
  currentTimeMillisUnsafe() {
    return Date.now();
  }
  currentTimeMillis = /* @__PURE__ */ sync(() => this.currentTimeMillisUnsafe());
  currentTimeNanosUnsafe() {
    return wallTimeNanos();
  }
  currentTimeNanos = /* @__PURE__ */ sync(() => this.currentTimeNanosUnsafe());
  monotonicTimeNanosUnsafe() {
    return monotonicNowNanos();
  }
  monotonicTimeNanos = /* @__PURE__ */ sync(() => this.monotonicTimeNanosUnsafe());
  sleep(duration) {
    return this.sleepMillis(toMillis(duration));
  }
  sleepMillis(millis) {
    if (millis <= 0)
      return yieldNow;
    else if (!Number.isFinite(millis))
      return never;
    return callback((resume) => {
      const continuation = millis > MAX_TIMER_MILLIS ? this.sleepMillis(millis - MAX_TIMER_MILLIS) : void_;
      const handle = setTimeout(() => resume(continuation), Math.min(millis, MAX_TIMER_MILLIS));
      return sync(() => clearTimeout(handle));
    });
  }
}
var nanosPerMilli = /* @__PURE__ */ BigInt(1e6);
var monotonicNowNanos = /* @__PURE__ */ function() {
  const processHrtime = globalThis.process?.hrtime;
  if (typeof processHrtime?.bigint === "function") {
    return () => processHrtime.bigint();
  }
  if (typeof performance !== "undefined" && typeof performance.now === "function") {
    return () => BigInt(Math.round(performance.now() * 1e6));
  }
  let previous = /* @__PURE__ */ BigInt(0);
  return () => {
    const current = BigInt(Date.now()) * nanosPerMilli;
    if (current > previous) {
      previous = current;
    }
    return previous;
  };
}();
var wallTimeNanos = /* @__PURE__ */ function() {
  const reanchorThresholdNanos = /* @__PURE__ */ BigInt(1e9);
  let origin;
  return () => {
    const monotonic = monotonicNowNanos();
    const wall = BigInt(Date.now()) * nanosPerMilli;
    if (origin === undefined) {
      origin = wall - monotonic;
    } else {
      const projected = origin + monotonic;
      const skew = wall > projected ? wall - projected : projected - wall;
      if (skew > reanchorThresholdNanos) {
        origin = wall - monotonic;
      }
    }
    return origin + monotonic;
  };
}();
var clockWith = (f) => withFiber((fiber) => f(fiber.getRef(ClockRef)));
var sleep = (duration) => clockWith((clock) => clock.sleep(fromInputUnsafe(duration)));
var currentTimeMillis = /* @__PURE__ */ clockWith((clock) => clock.currentTimeMillis);
var TimeoutErrorTypeId = "~effect/Cause/TimeoutError";
var isTimeoutError = (u) => hasProperty(u, TimeoutErrorTypeId);
var AsyncFiberErrorTypeId = "~effect/Cause/AsyncFiberError";
class AsyncFiberError extends (/* @__PURE__ */ TaggedError("AsyncFiberError")) {
  [AsyncFiberErrorTypeId] = AsyncFiberErrorTypeId;
  constructor(fiber) {
    super({
      message: "An asynchronous Effect was executed with Effect.runSync",
      fiber
    });
  }
}
var UnknownErrorTypeId = "~effect/Cause/UnknownError";
class UnknownError extends (/* @__PURE__ */ TaggedError("UnknownError")) {
  [UnknownErrorTypeId] = UnknownErrorTypeId;
  constructor(cause, message) {
    super({
      message,
      cause
    });
  }
}
var logLevelToOrder = (level) => {
  switch (level) {
    case "All":
      return Number.MIN_SAFE_INTEGER;
    case "Fatal":
      return 50000;
    case "Error":
      return 40000;
    case "Warn":
      return 30000;
    case "Info":
      return 20000;
    case "Debug":
      return 1e4;
    case "Trace":
      return 0;
    case "None":
      return Number.MAX_SAFE_INTEGER;
  }
};
var LogLevelOrder = /* @__PURE__ */ mapInput(Number2, logLevelToOrder);
var isLogLevelGreaterThan = /* @__PURE__ */ isGreaterThan(LogLevelOrder);
var LoggerTypeId = "~effect/Logger";
var LoggerProto = {
  [LoggerTypeId]: {
    _Message: identity,
    _Output: identity
  },
  pipe() {
    return pipeArguments(this, arguments);
  }
};
var colors = {
  bold: "1",
  red: "31",
  green: "32",
  yellow: "33",
  blue: "34",
  cyan: "36",
  white: "37",
  gray: "90",
  black: "30",
  bgBrightRed: "101"
};
var logLevelColors = {
  None: [],
  All: [],
  Trace: [colors.gray],
  Debug: [colors.blue],
  Info: [colors.green],
  Warn: [colors.yellow],
  Error: [colors.red],
  Fatal: [colors.bgBrightRed, colors.black]
};
function interruptChildrenPatch() {
  fiberMiddleware.interruptChildren ??= fiberInterruptChildren;
}
var undefined_ = /* @__PURE__ */ succeed3(undefined);

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Cause.js
var isFailReason2 = isFailReason;
var fromReasons = causeFromReasons;
var fail4 = causeFail;
var map6 = causeMap;
var squash = causeSquash;
var findError2 = findError;
var hasInterrupts2 = hasInterrupts;
var isDone2 = isDone;
var done2 = done;
var isTimeoutError2 = isTimeoutError;
// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Clock.js
var currentTimeMillis2 = currentTimeMillis;
// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Exit.js
var succeed4 = exitSucceed;
var failCause2 = exitFailCause;
var fail5 = exitFail;
var void_2 = exitVoid;
var isSuccess3 = exitIsSuccess;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Scope.js
var makeUnsafe2 = scopeMakeUnsafe;
var provide = provideScope;
var addFinalizerExit = scopeAddFinalizerExit;
var addFinalizer = scopeAddFinalizer;
var forkUnsafe2 = scopeForkUnsafe;
var close = scopeClose;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Layer.js
var TypeId5 = "~effect/Layer";
var LayerProto = {
  [TypeId5]: {
    _ROut: identity,
    _E: identity,
    _RIn: identity
  },
  pipe() {
    return pipeArguments(this, arguments);
  }
};
var fromBuildUnsafe = (build) => {
  const self = Object.create(LayerProto);
  self.build = build;
  return self;
};
var fromBuild = (build) => fromBuildUnsafe((memoMap, scope) => {
  const layerScope = forkUnsafe2(scope);
  return onExit(build(memoMap, layerScope), (exit) => exit._tag === "Failure" ? close(layerScope, exit) : void_);
});
var fromBuildMemo = (build) => {
  const self = fromBuild((memoMap, scope) => memoMap.getOrElseMemoize(self, scope, build));
  return self;
};
var effect = function() {
  if (arguments.length === 1) {
    return (effect) => effectImpl(arguments[0], effect);
  }
  return effectImpl(arguments[0], arguments[1]);
};
var effectImpl = (service, effect) => effectContext(map5(effect, (value) => make3(service, value)));
var effectContext = (effect) => fromBuildMemo((_, scope) => provide(effect, scope));
var mergeAllEffect = (layers, memoMap, scope) => {
  const parentScope = forkUnsafe2(scope, "parallel");
  return forEach(layers, (layer) => layer.build(memoMap, forkUnsafe2(parentScope, "sequential")), {
    concurrency: layers.length
  }).pipe(map5((context) => mergeAll(...context)));
};
var mergeAll2 = (...layers) => fromBuild((memoMap, scope) => mergeAllEffect(layers, memoMap, scope));
var provideWith = (self, that, f) => fromBuild((memoMap, scope) => flatMap(Array.isArray(that) ? mergeAllEffect(that, memoMap, scope) : that.build(memoMap, scope), (context) => self.build(memoMap, scope).pipe(provideContext(context), map5((merged) => f(merged, context)))));
var provide2 = /* @__PURE__ */ dual(2, (self, that) => provideWith(self, that, identity));
var provideMerge = /* @__PURE__ */ dual(2, (self, that) => provideWith(self, that, (self, that) => merge(that, self)));

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/random.js
var Random = /* @__PURE__ */ Reference("effect/Random", {
  defaultValue: () => ({
    nextIntUnsafe() {
      return Math.floor(Math.random() * (Number.MAX_SAFE_INTEGER - Number.MIN_SAFE_INTEGER + 1)) + Number.MIN_SAFE_INTEGER;
    },
    nextDoubleUnsafe() {
      return Math.random();
    }
  })
});

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Pull.js
var catchDone = /* @__PURE__ */ dual(2, (effect, f) => catchCauseFilter(effect, filterDoneLeftover, (l) => f(l)));
var isDoneCause = (cause) => cause.reasons.some(isDoneFailure);
var isDoneFailure = (failure) => failure._tag === "Fail" && isDone2(failure.error);
var filterDone = (cause) => {
  let done;
  let hasFailure = false;
  for (const reason of cause.reasons) {
    if (isDoneFailure(reason)) {
      done ??= reason.error;
    } else if (reason._tag !== "Interrupt") {
      hasFailure = true;
    }
  }
  if (done === undefined)
    return fail2(cause);
  return hasFailure ? fail2(fromReasons(cause.reasons.filter((reason) => !isDoneFailure(reason)))) : succeed2(done);
};
var filterDoneLeftover = (cause) => {
  const done = filterDone(cause);
  return isFailure2(done) ? done : succeed2(done.success.value);
};
var doneExitFromCause = (cause) => {
  const halt = filterDone(cause);
  return !isFailure2(halt) ? succeed4(halt.success.value) : failCause2(halt.failure);
};
var matchEffect2 = /* @__PURE__ */ dual(2, (self, options) => matchCauseEffect(self, {
  onSuccess: options.onSuccess,
  onFailure: (cause) => {
    const halt = filterDone(cause);
    return !isFailure2(halt) ? options.onDone(halt.success.value) : options.onFailure(halt.failure);
  }
}));

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Schedule.js
var TypeId6 = "~effect/Schedule";
var randomNext = /* @__PURE__ */ Random.useSync((random) => random.nextDoubleUnsafe());
var CurrentMetadata = /* @__PURE__ */ Reference("effect/Schedule/CurrentMetadata", {
  defaultValue: /* @__PURE__ */ constant({
    input: undefined,
    output: undefined,
    duration: zero,
    attempt: 0,
    start: 0,
    now: 0,
    elapsed: 0,
    elapsedSincePrevious: 0
  })
});
var ScheduleProto = {
  [TypeId6]: {
    _Out: identity,
    _In: identity,
    _Env: identity
  },
  pipe() {
    return pipeArguments(this, arguments);
  }
};
var isSchedule = (u) => hasProperty(u, TypeId6);
var fromStep = (step) => {
  const self = Object.create(ScheduleProto);
  self.step = step;
  return self;
};
var metadataFn = () => {
  let n = 0;
  let previous;
  let start;
  return (now, input) => {
    if (start === undefined)
      start = now;
    const elapsed = now - start;
    const elapsedSincePrevious = previous === undefined ? 0 : now - previous;
    previous = now;
    return {
      input,
      attempt: ++n,
      start,
      now,
      elapsed,
      elapsedSincePrevious
    };
  };
};
var fromStepWithMetadata = (step) => fromStep(map5(step, (f) => {
  const meta = metadataFn();
  return (now, input) => f(meta(now, input));
}));
var toStep = (schedule) => catchCause(schedule.step, (cause) => succeed3(() => failCause(cause)));
var toStepWithMetadata = (schedule) => clockWith((clock) => map5(toStep(schedule), (step) => {
  const metaFn = metadataFn();
  return (input) => suspend(() => {
    const now = clock.currentTimeMillisUnsafe();
    return flatMap(step(now, input), ([output, duration]) => {
      const meta = metaFn(now, input);
      meta.output = output;
      meta.duration = duration;
      return as(sleep(duration), meta);
    });
  });
}));
var max3 = (schedules) => fromStep(map5(all(schedules.map(toStep)), (steps) => (now, input) => flatMap(forEach(steps, (step) => matchEffect2(step(now, input), {
  onSuccess: (result) => succeed3(result[1]),
  onDone: () => undefined_,
  onFailure: failCause
})), (results) => {
  const duration = maxDuration(results);
  if (duration === undefined) {
    return done2(zero);
  }
  return succeed3([duration, duration]);
})));
var maxDuration = (results) => {
  let max = results[0];
  for (let i = 1;i < results.length; i++) {
    max = results[i] && max && max2(max, results[i]);
    if (max === undefined)
      break;
  }
  return max;
};
var min3 = (schedules) => fromStep(map5(all(schedules.map(toStep)), (steps) => (now, input) => flatMap(forEach(steps, (step) => matchEffect2(step(now, input), {
  onSuccess: (result) => succeed3(result[1]),
  onDone: () => undefined_,
  onFailure: failCause
})), (results) => {
  const duration = minDuration(results);
  if (duration === undefined) {
    return done2(zero);
  }
  return succeed3([duration, duration]);
})));
var minDuration = (results) => {
  let min = undefined;
  for (let i = 0;i < results.length; i++) {
    const duration = results[i];
    if (duration !== undefined) {
      min = min === undefined ? duration : min2(min, duration);
    }
  }
  return min;
};
var exponential = (base, factor = 2) => {
  const baseMillis = toMillis(fromInputUnsafe(base));
  return fromStepWithMetadata(succeed3((meta) => {
    const duration = millis(baseMillis * Math.pow(factor, meta.attempt - 1));
    return succeed3([duration, duration]);
  }));
};
var modifyDelay = /* @__PURE__ */ dual(2, (self, f) => fromStep(map5(toStep(self), (step) => {
  const meta = metadataFn();
  return (now, input) => flatMap(step(now, input), ([output, duration]) => map5(f({
    ...meta(now, input),
    output,
    duration
  }), (replacement) => [output, fromInputUnsafe(replacement)]));
})));
var jittered = (self) => modifyDelay(self, ({
  duration
}) => map5(randomNext, (random) => {
  const millis2 = toMillis(duration);
  return millis(millis2 * 0.8 * (1 - random) + millis2 * 1.2 * random);
}));
var passthrough = (self) => fromStep(map5(toStep(self), (step) => (now, input) => matchEffect2(step(now, input), {
  onSuccess: (result) => succeed3([input, result[1]]),
  onFailure: failCause,
  onDone: () => done2(input)
})));
var recurs = (times) => while_(forever2, ({
  attempt
}) => succeed3(attempt <= times));
var spaced = (duration) => {
  const decoded = fromInputUnsafe(duration);
  return fromStepWithMetadata(succeed3((meta) => succeed3([meta.attempt - 1, decoded])));
};
var while_ = /* @__PURE__ */ dual(2, (self, predicate) => fromStep(map5(toStep(self), (step) => {
  const meta = metadataFn();
  return (now, input) => flatMap(step(now, input), (result) => {
    const [output, duration] = result;
    const eff = predicate({
      ...meta(now, input),
      output,
      duration
    });
    return flatMap(isEffect(eff) ? eff : succeed3(eff), (check) => check ? succeed3(result) : done2(output));
  });
})));
var forever2 = /* @__PURE__ */ spaced(zero);
var setInputType = () => (self) => self;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/schedule.js
var repeatOrElse = /* @__PURE__ */ dual(3, (self, schedule, orElse) => flatMap(toStepWithMetadata(schedule), (step) => {
  let meta = CurrentMetadata.defaultValue();
  return catch_(forever(tap(flatMap(suspend(() => provideService(self, CurrentMetadata, meta)), step), (meta_) => sync(() => {
    meta = meta_;
  })), {
    disableYield: true
  }), (error) => isDone(error) ? succeed3(error.value) : orElse(error, meta.attempt === 0 ? none2() : some2(meta)));
}));
var retryOrElse = /* @__PURE__ */ dual(3, (self, policy, orElse) => flatMap(toStepWithMetadata(policy), (step) => {
  let meta = CurrentMetadata.defaultValue();
  let lastError;
  const loop = catch_(suspend(() => provideService(self, CurrentMetadata, meta)), (error) => {
    lastError = error;
    return flatMap(step(error), (meta_) => {
      meta = meta_;
      return loop;
    });
  });
  return catchDone(loop, (out) => internalCall(() => orElse(lastError, out)));
}));
var repeat = /* @__PURE__ */ dual(2, (self, options) => {
  const schedule = typeof options === "function" ? options(identity) : isSchedule(options) ? options : buildFromOptions(options);
  return repeatOrElse(self, schedule, fail3);
});
var retry = /* @__PURE__ */ dual(2, (self, options) => {
  const schedule = typeof options === "function" ? options(identity) : isSchedule(options) ? options : buildFromOptions(options);
  return retryOrElse(self, schedule, fail3);
});
var passthroughForever = /* @__PURE__ */ passthrough(forever2);
var buildFromOptions = (options) => {
  let schedule = options.schedule ? passthrough(options.schedule) : passthroughForever;
  if (options.while) {
    schedule = while_(schedule, ({
      input
    }) => {
      const applied = options.while(input);
      return isEffect(applied) ? applied : succeed3(applied);
    });
  }
  if (options.until) {
    schedule = while_(schedule, ({
      input
    }) => {
      const applied = options.until(input);
      return isEffect(applied) ? map5(applied, (b) => !b) : succeed3(!applied);
    });
  }
  if (options.times !== undefined) {
    schedule = while_(schedule, ({
      attempt
    }) => succeed3(attempt <= options.times));
  }
  return schedule;
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Effect.js
var whileLoop2 = whileLoop;
var promise2 = promise;
var tryPromise2 = tryPromise;
var succeed5 = succeed3;
var succeedNone2 = succeedNone;
var suspend2 = suspend;
var sync2 = sync;
var void_3 = void_;
var callback2 = callback;
var never2 = never;
var gen2 = gen;
var fail6 = fail3;
var failCause3 = failCause;
var failCauseSync2 = failCauseSync;
var die2 = die;
var try_3 = try_2;
var yieldNow2 = yieldNow;
var withFiber2 = withFiber;
var fromResult2 = fromResult;
var flatMap2 = flatMap;
var flatten3 = flatten2;
var andThen2 = andThen;
var tap2 = tap;
var result2 = result;
var exit2 = exit;
var map7 = map5;
var as2 = as;
var asVoid2 = asVoid;
var catch_2 = catch_;
var catchCause2 = catchCause;
var mapError2 = mapError;
var retry2 = retry;
var timeoutOrElse2 = timeoutOrElse;
var raceFirst2 = raceFirst;
var matchCauseEffect2 = matchCauseEffect;
var context2 = context;
var contextWith2 = contextWith;
var provideContext2 = provideContext;
var updateContext2 = updateContext;
var provideService2 = provideService;
var acquireRelease2 = acquireRelease;
var onError2 = onError;
var onExit2 = onExit;
var cached2 = cached;
var onInterrupt2 = onInterrupt;
var uninterruptibleMask2 = uninterruptibleMask;
var forever3 = forever;
var repeat2 = repeat;
var useSpan2 = useSpan;
var withSpan2 = withSpan;
var withParentSpan2 = withParentSpan;
var forkChild2 = forkChild;
var forkIn2 = forkIn;
var runFork2 = runFork;
var runForkWith2 = runForkWith;
var runPromise2 = runPromise;
var runSync2 = runSync;
var runSyncExit2 = runSyncExit;
var fnUntraced2 = fnUntraced;
var fn2 = fn;
var mapEager2 = mapEager;
var mapErrorEager2 = mapErrorEager;
var flatMapEager2 = flatMapEager;
var fnUntracedEager2 = fnUntracedEager;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Fiber.js
var join = fiberJoin;
var interrupt2 = fiberInterrupt;
var runIn = fiberRunIn;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Latch.js
var makeUnsafe3 = makeLatchUnsafe;
var make6 = makeLatch;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/MutableRef.js
var TypeId7 = "~effect/MutableRef";
var MutableRefProto = {
  [TypeId7]: TypeId7,
  ...PipeInspectableProto,
  toJSON() {
    return {
      _id: "MutableRef",
      current: toJson(this.current)
    };
  }
};
var make7 = (value) => {
  const ref = Object.create(MutableRefProto);
  ref.current = value;
  return ref;
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/MutableList.js
var Empty = /* @__PURE__ */ Symbol.for("effect/MutableList/Empty");
var make8 = () => ({
  head: undefined,
  tail: undefined,
  length: 0
});
var emptyBucket = () => ({
  array: [],
  mutable: true,
  offset: 0,
  next: undefined
});
var append2 = (self, message) => {
  if (!self.tail) {
    self.head = self.tail = emptyBucket();
  } else if (!self.tail.mutable) {
    self.tail.next = emptyBucket();
    self.tail = self.tail.next;
  }
  self.tail.array.push(message);
  self.length++;
};
var clear = (self) => {
  self.head = self.tail = undefined;
  self.length = 0;
};
var takeN = (self, n) => {
  if (n <= 0 || !self.head)
    return [];
  n = Math.min(n, self.length);
  if (n === self.length && self.head?.offset === 0 && !self.head.next) {
    const array = self.head.array;
    clear(self);
    return array;
  }
  const array = new Array(n);
  let index = 0;
  let chunk = self.head;
  while (chunk) {
    while (chunk.offset < chunk.array.length) {
      array[index++] = chunk.array[chunk.offset];
      if (chunk.mutable)
        chunk.array[chunk.offset] = undefined;
      chunk.offset++;
      if (index === n) {
        self.head = chunk;
        self.length -= n;
        if (self.length === 0)
          clear(self);
        return array;
      }
    }
    chunk = chunk.next;
  }
  clear(self);
  return array;
};
var take = (self) => {
  if (!self.head)
    return Empty;
  const message = self.head.array[self.head.offset];
  if (self.head.mutable)
    self.head.array[self.head.offset] = undefined;
  self.head.offset++;
  self.length--;
  if (self.head.offset === self.head.array.length) {
    if (self.head.next) {
      self.head = self.head.next;
    } else {
      clear(self);
    }
  }
  return message;
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Queue.js
var TypeId8 = "~effect/Queue";
var EnqueueTypeId = "~effect/Queue/Enqueue";
var DequeueTypeId = "~effect/Queue/Dequeue";
var variance = {
  _A: identity,
  _E: identity
};
var QueueProto = {
  [TypeId8]: variance,
  [EnqueueTypeId]: variance,
  [DequeueTypeId]: variance,
  ...PipeInspectableProto,
  toJSON() {
    return {
      _id: "effect/Queue",
      state: this.state._tag,
      size: sizeUnsafe(this)
    };
  }
};
var make9 = (options) => withFiber((fiber) => {
  const self = Object.create(QueueProto);
  self.dispatcher = fiber.currentDispatcher;
  self.capacity = options?.capacity ?? Number.POSITIVE_INFINITY;
  self.strategy = options?.strategy ?? "suspend";
  self.messages = make8();
  self.scheduleRunning = false;
  self.state = {
    _tag: "Open",
    takers: new Set,
    offers: new Set,
    awaiters: new Set
  };
  return succeed3(self);
});
var bounded = (capacity) => make9({
  capacity
});
var unbounded = () => make9();
var offer = (self, message) => suspend(() => {
  if (self.state._tag !== "Open") {
    return exitFalse;
  } else if (self.messages.length >= self.capacity) {
    switch (self.strategy) {
      case "dropping":
        return exitFalse;
      case "suspend":
        if (self.capacity <= 0 && self.state.takers.size > 0) {
          append2(self.messages, message);
          releaseTakers(self);
          return exitTrue;
        }
        return offerRemainingSingle(self, message);
      case "sliding":
        take(self.messages);
        append2(self.messages, message);
        return exitTrue;
    }
  }
  append2(self.messages, message);
  scheduleReleaseTaker(self);
  return exitTrue;
});
var offerUnsafe = (self, message) => {
  if (self.state._tag !== "Open") {
    return false;
  } else if (self.messages.length >= self.capacity) {
    if (self.strategy === "sliding") {
      take(self.messages);
      append2(self.messages, message);
      return true;
    } else if (self.capacity <= 0 && self.state.takers.size > 0) {
      append2(self.messages, message);
      releaseTakers(self);
      return true;
    }
    return false;
  }
  append2(self.messages, message);
  scheduleReleaseTaker(self);
  return true;
};
var failCause4 = /* @__PURE__ */ dual(2, (self, cause) => sync(() => failCauseUnsafe(self, cause)));
var failCauseUnsafe = (self, cause) => {
  if (self.state._tag !== "Open") {
    return false;
  }
  const exit = exitFailCause(cause);
  const fail = exitZipRight(exit, exitFailDone);
  if (self.state.offers.size === 0 && self.messages.length === 0) {
    finalize(self, fail);
    return true;
  }
  self.state = {
    ...self.state,
    _tag: "Closing",
    exit: fail
  };
  return true;
};
var shutdown = (self) => sync(() => {
  if (self.state._tag === "Done") {
    return true;
  }
  clear(self.messages);
  const offers = self.state.offers;
  finalize(self, self.state._tag === "Open" ? exitInterrupt2 : self.state.exit);
  if (offers.size > 0) {
    for (const entry of offers) {
      if (entry._tag === "Single") {
        entry.resume(exitFalse);
      } else {
        entry.resume(exitSucceed(entry.remaining.slice(entry.offset)));
      }
    }
    offers.clear();
  }
  return true;
});
var takeAll2 = (self) => takeBetween(self, 1, Number.POSITIVE_INFINITY);
var takeBetween = (self, min, max) => suspend(() => takeBetweenUnsafe(self, min, max) ?? andThen(awaitTake(self), takeBetween(self, 1, max)));
var take2 = (self) => suspend(() => takeUnsafe(self) ?? andThen(awaitTake(self), take2(self)));
var takeUnsafe = (self) => {
  if (self.state._tag === "Done") {
    return self.state.exit;
  }
  if (self.messages.length > 0) {
    const message = take(self.messages);
    releaseCapacity(self);
    return exitSucceed(message);
  } else if (self.capacity <= 0 && self.state.offers.size > 0) {
    self.capacity = 1;
    releaseCapacity(self);
    self.capacity = 0;
    const message = take(self.messages);
    releaseCapacity(self);
    return exitSucceed(message);
  }
  return;
};
var sizeUnsafe = (self) => self.state._tag === "Done" ? 0 : self.messages.length;
var exitFalse = /* @__PURE__ */ exitSucceed(false);
var exitTrue = /* @__PURE__ */ exitSucceed(true);
var exitFailDone = /* @__PURE__ */ exitFail(/* @__PURE__ */ Done());
var exitInterrupt2 = /* @__PURE__ */ exitInterrupt();
var releaseTakers = (self) => {
  self.scheduleRunning = false;
  if (self.state._tag === "Done" || self.state.takers.size === 0) {
    return;
  }
  for (const taker of self.state.takers) {
    self.state.takers.delete(taker);
    taker(exitVoid);
    if (self.messages.length === 0) {
      break;
    }
  }
};
var scheduleReleaseTaker = (self) => {
  if (self.scheduleRunning || self.state._tag === "Done" || self.state.takers.size === 0) {
    return;
  }
  self.scheduleRunning = true;
  self.dispatcher.scheduleTask(() => releaseTakers(self), 0);
};
var takeBetweenUnsafe = (self, min, max) => {
  if (self.state._tag === "Done") {
    return self.state.exit;
  } else if (max <= 0 || min <= 0) {
    return exitSucceed([]);
  } else if (self.capacity <= 0 && self.state.offers.size > 0) {
    self.capacity = 1;
    releaseCapacity(self);
    self.capacity = 0;
    const messages = [take(self.messages)];
    releaseCapacity(self);
    return exitSucceed(messages);
  }
  min = Math.min(min, self.capacity || 1);
  if (min <= self.messages.length) {
    const messages = takeN(self.messages, max);
    releaseCapacity(self);
    return exitSucceed(messages);
  }
};
var offerRemainingSingle = (self, message) => {
  return callback((resume) => {
    if (self.state._tag !== "Open") {
      return resume(exitFalse);
    }
    const entry = {
      _tag: "Single",
      message,
      resume
    };
    self.state.offers.add(entry);
    return sync(() => {
      if (self.state._tag === "Open") {
        self.state.offers.delete(entry);
      }
    });
  });
};
var releaseCapacity = (self) => {
  if (self.state._tag === "Done") {
    return isDoneCause(self.state.exit.cause);
  } else if (self.state.offers.size === 0) {
    if (self.state._tag === "Closing" && self.messages.length === 0) {
      finalize(self, self.state.exit);
      return isDoneCause(self.state.exit.cause);
    }
    return false;
  }
  let n = self.capacity - self.messages.length;
  for (const entry of self.state.offers) {
    if (n === 0)
      break;
    else if (entry._tag === "Single") {
      append2(self.messages, entry.message);
      n--;
      entry.resume(exitTrue);
      self.state.offers.delete(entry);
    } else {
      for (;entry.offset < entry.remaining.length; entry.offset++) {
        if (n === 0)
          return false;
        append2(self.messages, entry.remaining[entry.offset]);
        n--;
      }
      entry.resume(exitSucceed([]));
      self.state.offers.delete(entry);
    }
  }
  return false;
};
var awaitTake = (self) => callback((resume) => {
  if (self.state._tag === "Done") {
    return resume(self.state.exit);
  }
  self.state.takers.add(resume);
  return sync(() => {
    if (self.state._tag !== "Done") {
      self.state.takers.delete(resume);
    }
  });
});
var finalize = (self, exit) => {
  if (self.state._tag === "Done") {
    return;
  }
  const openState = self.state;
  self.state = {
    _tag: "Done",
    exit
  };
  for (const taker of openState.takers) {
    taker(exit);
  }
  openState.takers.clear();
  for (const awaiter of openState.awaiters) {
    awaiter(exit);
  }
  openState.awaiters.clear();
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Semaphore.js
var makeUnsafe4 = (permits) => new SemaphoreImpl(permits);
var waitForPermits = (self, n, effect) => callback((resume) => {
  if (self.free >= n)
    return resume(effect);
  const observer = () => {
    if (self.free < n)
      return;
    self.waiters.delete(observer);
    resume(effect);
  };
  self.waiters.add(observer);
  return sync(() => {
    self.waiters.delete(observer);
  });
});

class SemaphoreImpl {
  waiters = /* @__PURE__ */ new Set;
  taken = 0;
  permits;
  constructor(permits) {
    this.permits = permits;
  }
  get free() {
    return this.permits - this.taken;
  }
  take(n) {
    const take = suspend(() => {
      if (this.free < n) {
        return waitForPermits(this, n, take);
      }
      this.taken += n;
      return succeed3(n);
    });
    return take;
  }
  takeIfAvailable(n) {
    return suspend(() => {
      if (this.free < n)
        return succeed3(false);
      this.taken += n;
      return succeed3(true);
    });
  }
  releaseUnsafe(fiber, n) {
    this.taken -= n;
    if (this.waiters.size > 0) {
      fiber.currentDispatcher.scheduleTask(() => {
        for (const observer of this.waiters) {
          if (this.free <= 0)
            break;
          observer();
        }
      }, 0);
    }
    return this.free;
  }
  resize(permits) {
    return withFiber((fiber) => {
      this.permits = permits;
      if (this.free < 0)
        return void_;
      this.releaseUnsafe(fiber, 0);
      return void_;
    });
  }
  release(n) {
    return withFiber((fiber) => succeed3(this.releaseUnsafe(fiber, n)));
  }
  get releaseAll() {
    return withFiber((fiber) => succeed3(this.releaseUnsafe(fiber, this.taken)));
  }
  withPermits(n) {
    return (self) => uninterruptibleMask((restore) => {
      const acquire = suspend(() => {
        if (this.free < n) {
          const wait = waitForPermits(this, n, void_);
          return flatMap(restore(wait), () => acquire);
        }
        this.taken += n;
        return onExitPrimitive(restore(self), () => {
          this.releaseUnsafe(getCurrentFiber(), n);
          return;
        }, true);
      });
      return acquire;
    });
  }
  withPermit = /* @__PURE__ */ this.withPermits(1);
  withPermitsIfAvailable(n) {
    return (self) => uninterruptibleMask((restore) => {
      if (this.free < n)
        return succeedNone;
      this.taken += n;
      return onExitPrimitive(restore(asSome(self)), () => {
        this.releaseUnsafe(getCurrentFiber(), n);
        return;
      }, true);
    });
  }
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Channel.js
var TypeId9 = "~effect/Channel";
var isChannel = (u) => hasProperty(u, TypeId9);
var ChannelProto = {
  [TypeId9]: {
    _Env: identity,
    _InErr: identity,
    _InElem: identity,
    _OutErr: identity,
    _OutElem: identity
  },
  pipe() {
    return pipeArguments(this, arguments);
  }
};
var fromTransform = (transform) => {
  const self = Object.create(ChannelProto);
  self.transform = (upstream, scope) => catchCause2(transform(upstream, scope), (cause) => succeed5(failCause3(cause)));
  return self;
};
var transformPull = (self, f) => fromTransform((upstream, scope) => flatMap2(toTransform(self)(upstream, scope), (pull) => f(pull, scope)));
var fromPull = (effect) => fromTransform((_, __) => effect);
var fromTransformBracket = (f) => fromTransform(fnUntraced2(function* (upstream, scope) {
  const closableScope = forkUnsafe2(scope);
  const onCause = (cause) => close(closableScope, doneExitFromCause(cause));
  const pull = yield* onError2(f(upstream, scope, closableScope), onCause);
  return onError2(pull, onCause);
}));
var toTransform = (channel) => channel.transform;
var DefaultChunkSize = 4096;
var suspend3 = (evaluate) => fromTransform((upstream, scope) => suspend2(() => toTransform(evaluate())(upstream, scope)));
var fromIteratorArray = (iterator, chunkSize = DefaultChunkSize) => fromPull(sync2(() => {
  const iter = iterator();
  let done = none2();
  return suspend2(() => {
    if (done._tag === "Some")
      return done2(done.value);
    const buffer = [];
    while (buffer.length < chunkSize) {
      const state = iter.next();
      if (state.done) {
        if (buffer.length === 0) {
          return done2(state.value);
        }
        done = some2(state.value);
        break;
      }
      buffer.push(state.value);
    }
    return succeed5(buffer);
  });
}));
var fromIterableArray = (iterable, chunkSize = DefaultChunkSize) => fromIteratorArray(() => iterable[Symbol.iterator](), chunkSize);
var succeed6 = (value) => fromEffect(succeed5(value));
var empty3 = /* @__PURE__ */ fromPull(/* @__PURE__ */ succeed5(/* @__PURE__ */ done2()));
var fail7 = (error) => fromPull(succeed5(fail6(error)));
var failCause5 = (cause) => fromPull(failCause3(cause));
var fromEffect = (effect) => fromPull(sync2(() => {
  let done = false;
  return suspend2(() => {
    if (done)
      return done2();
    done = true;
    return effect;
  });
}));
var fromQueueArray = (queue) => fromPull(succeed5(takeAll2(queue)));
var fromReadableStream = (options) => fromTransform((_, scope) => readableStreamToPullUnsafe({
  scope,
  readable: options.evaluate(),
  onError: options.onError,
  releaseLockOnEnd: options.releaseLockOnEnd
}));
var readableStreamToPullUnsafe = (options) => {
  const reader = options.readable.getReader();
  const exit = options.exit ?? make7(undefined);
  const pull = suspend2(() => {
    if (exit.current)
      return exit.current;
    return matchCauseEffect2(tryPromise2({
      try: () => reader.read(),
      catch: options.onError
    }), {
      onFailure: (cause) => exit.current ?? failCause3(cause),
      onSuccess: ({
        done,
        value
      }) => {
        if (exit.current)
          return exit.current;
        return done ? done2() : succeed5(of(value));
      }
    });
  });
  return as2(addFinalizer(options.scope, options.releaseLockOnEnd ? sync2(() => reader.releaseLock()) : promise2(() => reader.cancel().catch(constVoid))), pull);
};
var map8 = /* @__PURE__ */ dual(2, (self, f) => transformPull(self, (pull) => sync2(() => {
  let i = 0;
  return map7(pull, (o) => f(o, i++));
})));
var concurrencyIsSequential = (concurrency) => concurrency === undefined || concurrency !== "unbounded" && concurrency <= 1;
var mapEffect = /* @__PURE__ */ dual((args) => isChannel(args[0]), (self, f, options) => concurrencyIsSequential(options?.concurrency) ? mapEffectSequential(self, f) : mapEffectConcurrent(self, f, options));
var mapEffectSequential = (self, f) => fromTransform((upstream, scope) => {
  let i = 0;
  return map7(toTransform(self)(upstream, scope), flatMap2((o) => f(o, i++)));
});
var mapEffectConcurrent = (self, f, options) => fromTransformBracket(fnUntraced2(function* (upstream, scope, forkedScope) {
  let i = 0;
  const pull = yield* toTransform(self)(upstream, scope);
  const concurrencyN = options.concurrency === "unbounded" ? Number.MAX_SAFE_INTEGER : options.concurrency;
  const queue = yield* bounded(0);
  yield* addFinalizer(forkedScope, shutdown(queue));
  const runFork = runForkWith2(yield* context2());
  const trackFiber = runIn(forkedScope);
  if (options.unordered) {
    const semaphore = makeUnsafe4(concurrencyN);
    const release = constant(semaphore.release(1));
    const handle = matchCauseEffect2({
      onFailure: (cause) => flatMap2(failCause4(queue, cause), release),
      onSuccess: (value) => flatMap2(offer(queue, value), release)
    });
    yield* semaphore.take(1).pipe(flatMap2(() => pull), flatMap2((value) => {
      trackFiber(runFork(handle(f(value, i++))));
      return void_3;
    }), forever3({
      disableYield: true
    }), catchCause2((cause) => semaphore.withPermits(concurrencyN - 1)(failCause4(queue, cause))), forkIn2(forkedScope));
  } else {
    const effects = yield* bounded(concurrencyN - 2);
    yield* addFinalizer(forkedScope, shutdown(effects));
    yield* take2(effects).pipe(flatten3, flatMap2((value) => offer(queue, value)), forever3({
      disableYield: true
    }), catchCause2((cause) => failCause4(queue, cause)), forkIn2(forkedScope));
    let errorCause;
    const onExit = (exit) => {
      if (exit._tag === "Success")
        return;
      errorCause = exit.cause;
      failCauseUnsafe(queue, exit.cause);
    };
    yield* pull.pipe(flatMap2((value) => {
      if (errorCause)
        return failCause3(errorCause);
      const fiber = runFork(f(value, i++));
      trackFiber(fiber);
      fiber.addObserver(onExit);
      return offer(effects, join(fiber));
    }), forever3({
      disableYield: true
    }), catchCause2((cause) => offer(effects, failCause2(cause)).pipe(andThen2(failCause4(effects, cause)))), forkIn2(forkedScope));
  }
  return take2(queue);
}));
var flatMap3 = /* @__PURE__ */ dual((args) => isChannel(args[0]), (self, f, options) => concurrencyIsSequential(options?.concurrency) ? flatMapSequential(self, f) : flatMapConcurrent(self, f, options));
var flatMapSequential = (self, f) => fromTransform((upstream, scope) => map7(toTransform(self)(upstream, scope), (pull) => {
  let childPull;
  let childScope;
  const makePull = flatMap2(pull, (value) => {
    childScope ??= forkUnsafe2(scope);
    return flatMapEager2(toTransform(f(value))(upstream, childScope), (pull) => {
      childPull = catchHalt(pull);
      return childPull;
    });
  });
  const catchHalt = catchDone((_) => {
    childPull = undefined;
    if (childScope.state._tag === "Open" && scopeFinalizerCountUnsafe(childScope) === 1) {
      return makePull;
    }
    const close2 = close(childScope, void_2);
    childScope = undefined;
    return flatMap2(close2, () => makePull);
  });
  return suspend2(() => childPull ?? makePull);
}));
var flatMapConcurrent = (self, f, options) => self.pipe(map8(f), mergeAll3(options));
var flattenArray = (self) => transformPull(self, (pull) => {
  let array;
  let index = 0;
  const pump = suspend2(function loop() {
    if (array === undefined) {
      return flatMap2(pull, (array_) => {
        switch (array_.length) {
          case 0:
            return loop();
          case 1:
            return succeed5(array_[0]);
          default: {
            array = array_;
            return succeed5(array_[index++]);
          }
        }
      });
    }
    const next = array[index++];
    if (index >= array.length) {
      array = undefined;
      index = 0;
    }
    return succeed5(next);
  });
  return succeed5(pump);
});
var filterArray = /* @__PURE__ */ dual(2, (self, predicate) => transformPull(self, (pull) => succeed5(flatMap2(pull, function loop(arr) {
  const passes = [];
  for (let i = 0;i < arr.length; i++) {
    if (predicate(arr[i])) {
      passes.push(arr[i]);
    }
  }
  return isReadonlyArrayNonEmpty(passes) ? succeed5(passes) : flatMap2(pull, loop);
}))));
var catchCause3 = /* @__PURE__ */ dual(2, (self, f) => fromTransform((upstream, scope) => {
  let forkedScope = forkUnsafe2(scope);
  return map7(toTransform(self)(upstream, forkedScope), (pull) => {
    let currentPull = pull.pipe(catchCause2((cause) => {
      if (isDoneCause(cause)) {
        return failCause3(cause);
      }
      const toClose = forkedScope;
      forkedScope = forkUnsafe2(scope);
      return close(toClose, failCause2(cause)).pipe(andThen2(toTransform(f(cause))(upstream, forkedScope)), flatMap2((childPull) => {
        currentPull = childPull;
        return childPull;
      }));
    }));
    return suspend2(() => currentPull);
  });
}));
var catchCauseFilter2 = /* @__PURE__ */ dual(3, (self, filter, f) => catchCause3(self, (cause) => {
  const result = filter(cause);
  return isFailure2(result) ? failCause5(result.failure) : f(result.success, cause);
}));
var catch_3 = /* @__PURE__ */ dual(2, (self, f) => catchCauseFilter2(self, findError2, (e) => f(e)));
var mapError3 = /* @__PURE__ */ dual(2, (self, f) => catch_3(self, (err) => fail7(f(err))));
var mergeAll3 = /* @__PURE__ */ dual(2, (channels, {
  bufferSize = 16,
  concurrency,
  switch: switch_ = false
}) => fromTransformBracket(fnUntraced2(function* (upstream, scope, forkedScope) {
  const concurrencyN = concurrency === "unbounded" ? Number.MAX_SAFE_INTEGER : Math.max(1, concurrency);
  const semaphore = switch_ ? undefined : makeUnsafe4(concurrencyN);
  const doneLatch = yield* make6(true);
  const fibers = new Set;
  const queue = yield* bounded(bufferSize);
  yield* addFinalizer(forkedScope, shutdown(queue));
  const pull = yield* toTransform(channels)(upstream, scope);
  yield* gen2(function* () {
    while (true) {
      let pullFiber;
      if (semaphore) {
        if (fibers.size < concurrencyN) {
          yield* semaphore.take(1);
        } else {
          pullFiber = yield* forkChild2(pull);
          yield* raceFirst2(semaphore.take(1), andThen2(join(pullFiber), never2));
        }
      }
      const channel = pullFiber === undefined ? yield* pull : yield* join(pullFiber);
      const childScope = forkUnsafe2(forkedScope);
      const childPull = yield* toTransform(channel)(upstream, childScope);
      while (fibers.size >= concurrencyN) {
        const fiber = headUnsafe(fibers);
        fibers.delete(fiber);
        if (fibers.size === 0)
          yield* doneLatch.open;
        yield* interrupt2(fiber);
      }
      const fiber = yield* childPull.pipe(tap2(() => yieldNow2), flatMap2((value) => offer(queue, value)), forever3({
        disableYield: true
      }), onError2(fnUntraced2(function* (cause) {
        const halt = filterDone(cause);
        yield* exit2(close(childScope, !isFailure2(halt) ? succeed4(halt.success.value) : failCause2(halt.failure)));
        if (!fibers.has(fiber))
          return;
        fibers.delete(fiber);
        if (semaphore)
          yield* semaphore.release(1);
        if (fibers.size === 0)
          yield* doneLatch.open;
        if (isSuccess2(halt))
          return;
        return yield* failCause4(queue, cause);
      })), forkChild2);
      doneLatch.closeUnsafe();
      fibers.add(fiber);
    }
  }).pipe(catchCause2((cause) => {
    const halt = filterDone(cause);
    if (isSuccess2(halt)) {
      return doneLatch.whenOpen(failCause4(queue, cause));
    }
    return failCause4(queue, cause);
  }), forkIn2(forkedScope));
  return take2(queue);
})));
var unwrap = (channel) => fromTransform((upstream, scope) => {
  let pull;
  return succeed5(suspend2(() => {
    if (pull)
      return pull;
    return channel.pipe(provide(scope), flatMap2((channel) => toTransform(channel)(upstream, scope)), flatMap2((pull_) => pull = pull_));
  }));
});
var onExit3 = /* @__PURE__ */ dual(2, (self, finalizer) => fromTransformBracket((upstream, scope, forkedScope) => addFinalizerExit(forkedScope, finalizer).pipe(andThen2(toTransform(self)(upstream, scope)))));
var ensuring3 = /* @__PURE__ */ dual(2, (self, finalizer) => onExit3(self, (_) => finalizer));
var runWith = (self, f, onHalt) => suspend2(() => {
  const scope = makeUnsafe2();
  const makePull = toTransform(self)(done2(), scope);
  return catchDone(flatMap2(makePull, f), onHalt ? onHalt : succeed5).pipe(onExit2((exit) => close(scope, exit)));
});
var runForEach = /* @__PURE__ */ dual(2, (self, f) => runWith(self, (pull) => forever3(flatMap2(pull, f), {
  disableYield: true
})));
var runFold = /* @__PURE__ */ dual(3, (self, initial, f) => suspend2(() => {
  let state = initial();
  return runWith(self, (pull) => whileLoop2({
    while: constTrue,
    body: () => pull,
    step: (value) => {
      state = f(state, value);
    }
  }), () => succeed5(state));
}));
var toPullScoped = (self, scope) => toTransform(self)(done2(), scope);

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/stream.js
var TypeId10 = "~effect/Stream";
var streamVariance = {
  _R: identity,
  _E: identity,
  _A: identity
};
var StreamProto = {
  [TypeId10]: streamVariance,
  pipe() {
    return pipeArguments(this, arguments);
  }
};
var fromChannel = (channel) => {
  const self = Object.create(StreamProto);
  self.channel = channel;
  return self;
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Stream.js
var TypeId11 = "~effect/Stream";
var isStream = (u) => hasProperty(u, TypeId11);
var fromChannel2 = fromChannel;
var fromEffectSchedule = (effect, schedule) => fromPull2(gen2(function* () {
  const step = yield* toStepWithMetadata(schedule);
  let s = yield* provideService2(effect, CurrentMetadata, CurrentMetadata.defaultValue());
  let initial = true;
  const pull = suspend2(() => step(s)).pipe(flatMap2((meta) => provideService2(effect, CurrentMetadata, meta)), map7((next) => {
    s = next;
    return of(next);
  }));
  return suspend2(() => {
    if (initial) {
      initial = false;
      return succeed5(of(s));
    }
    return pull;
  });
}));
var fromPull2 = (pull) => fromChannel2(fromPull(pull));
var transformPull2 = (self, f) => fromChannel2(fromTransform((_, scope) => flatMap2(toPullScoped(self.channel, scope), (pull) => f(pull, scope))));
var toChannel = (stream) => stream.channel;
var empty4 = /* @__PURE__ */ fromChannel2(empty3);
var make10 = (...values) => fromArray2(values);
var suspend4 = (stream) => fromChannel2(suspend3(() => stream().channel));
var fail8 = (error) => fromChannel2(fail7(error));
var fromIterable2 = (iterable, options) => Array.isArray(iterable) && options?.chunkSize === undefined ? fromArray2(iterable) : fromChannel2(fromIterableArray(iterable, options?.chunkSize));
var fromIterableEffect = (iterable) => unwrap2(map7(iterable, fromIterable2));
var fromArray2 = (array) => isReadonlyArrayNonEmpty(array) ? fromChannel2(succeed6(array)) : empty4;
var fromQueue = (queue) => fromChannel2(fromQueueArray(queue));
var fromReadableStream2 = (options) => fromChannel2(fromReadableStream(options));
var unwrap2 = (effect) => fromChannel2(unwrap(map7(effect, toChannel)));
var map9 = /* @__PURE__ */ dual(2, (self, f) => suspend4(() => {
  let i = 0;
  return fromChannel2(map8(self.channel, map3((o) => f(o, i++))));
}));
var mapEffect2 = /* @__PURE__ */ dual((args) => isStream(args[0]), (self, f, options) => self.channel.pipe(flattenArray, mapEffect(f, options), map8(of), fromChannel2));
var flatMap4 = /* @__PURE__ */ dual((args) => isStream(args[0]), (self, f, options) => self.channel.pipe(flattenArray, flatMap3((a) => f(a).channel, options), fromChannel2));
var flatten4 = /* @__PURE__ */ dual((args) => isStream(args[0]), (self, options) => flatMap4(self, identity, options));
var flattenIterable = (self) => flatMap4(self, fromIterable2);
var concat = /* @__PURE__ */ dual(2, (self, that) => flatten4(fromArray2([self, that])));
var filter6 = /* @__PURE__ */ dual(2, (self, predicate) => fromChannel2(filterArray(toChannel(self), predicate)));
var mapError4 = /* @__PURE__ */ dual(2, (self, f) => fromChannel2(mapError3(self.channel, f)));
var takeUntil = /* @__PURE__ */ dual((args) => isStream(args[0]), (self, predicate, options) => transformPull2(self, (pull, _scope) => sync2(() => {
  let i = 0;
  let done = false;
  const pump = flatMap2(suspend2(() => done ? done2() : pull), (chunk) => {
    const index = chunk.findIndex((a) => predicate(a, i++));
    if (index >= 0) {
      done = true;
      const arr = chunk.slice(0, options?.excludeLast ? index : index + 1);
      return isReadonlyArrayNonEmpty(arr) ? succeed5(arr) : done2();
    }
    return succeed5(chunk);
  });
  return pump;
})));
var ensuring4 = /* @__PURE__ */ dual(2, (self, finalizer) => fromChannel2(ensuring3(self.channel, finalizer)));
var runCollect = (self) => runFold(self.channel, () => [], (acc, chunk) => {
  for (let i = 0;i < chunk.length; i++) {
    acc.push(chunk[i]);
  }
  return acc;
});
var runFold2 = /* @__PURE__ */ dual(3, (self, initial, f) => runFold(self.channel, initial, (acc, arr) => {
  for (let i = 0;i < arr.length; i++) {
    acc = f(acc, arr[i]);
  }
  return acc;
}));
var runForEachArray = /* @__PURE__ */ dual(2, (self, f) => runForEach(self.channel, f));
var toReadableStreamWith = /* @__PURE__ */ dual((args) => isStream(args[0]), (self, context, options) => {
  let currentResolve = undefined;
  let fiber = undefined;
  const latch = makeUnsafe3(false);
  return new ReadableStream({
    start(controller) {
      fiber = runFork2(provideContext2(runForEachArray(self, (chunk) => latch.whenOpen(sync2(() => {
        latch.closeUnsafe();
        for (let i = 0;i < chunk.length; i++) {
          controller.enqueue(chunk[i]);
        }
        currentResolve();
        currentResolve = undefined;
      }))), context));
      fiber.addObserver((exit) => {
        if (exit._tag === "Failure") {
          controller.error(squash(exit.cause));
        } else {
          controller.close();
        }
      });
    },
    pull() {
      return new Promise((resolve) => {
        currentResolve = resolve;
        latch.openUnsafe();
      });
    },
    cancel() {
      if (!fiber)
        return;
      return runPromise2(asVoid2(interrupt2(fiber)));
    }
  }, options?.strategy);
});
var toReadableStreamEffect = /* @__PURE__ */ dual((args) => isStream(args[0]), (self, options) => map7(context2(), (context) => toReadableStreamWith(self, context, options)));

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/schema/annotations.js
function resolve(ast) {
  return ast.checks ? ast.checks[ast.checks.length - 1].annotations : ast.annotations;
}
function resolveAt(key) {
  return (ast) => resolve(ast)?.[key];
}
var STRUCTURAL_ANNOTATION_KEY = "~structural";
var SENTINELS_ANNOTATION_KEY = "~sentinels";
var CONSTRUCTOR_ANNOTATION_KEY = "~constructor";
var resolveBrands = /* @__PURE__ */ resolveAt("brands");
var getExpected = /* @__PURE__ */ memoize((ast) => {
  const identifier = resolve(ast)?.identifier;
  if (typeof identifier === "string")
    return identifier;
  return ast.getExpected(getExpected);
});

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/schema/parser.js
var missing = /* @__PURE__ */ Symbol();
var succeed7 = succeed4;
var missingExit = /* @__PURE__ */ succeed7(missing);
var sameExit = /* @__PURE__ */ succeed7(missing);
var toOption = (value) => value === missing ? none2() : some2(value);
var fromOptionExit = (option) => option._tag === "None" ? missingExit : succeed7(option.value);

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/SchemaIssue.js
var TypeId12 = "~effect/SchemaIssue/Issue";
function isIssue(u) {
  return hasProperty(u, TypeId12) && u[TypeId12] === TypeId12;
}
function hasInput(issue) {
  return Object.hasOwn(issue, "input");
}

class Base {
  [TypeId12] = TypeId12;
  constructor(input, options) {
    if (options?.reportInput === true && input !== missing) {
      this.input = input;
    }
  }
}

class Filter extends Base {
  _tag = "Filter";
  filter;
  issue;
  constructor(filter, issue, input, options) {
    super(input, options);
    this.filter = filter;
    this.issue = issue;
  }
}

class Encoding extends Base {
  _tag = "Encoding";
  ast;
  issue;
  constructor(ast, issue, input, options) {
    super(input, options);
    this.ast = ast;
    this.issue = issue;
  }
}

class Pointer extends Base {
  _tag = "Pointer";
  path;
  issue;
  constructor(path, issue) {
    super();
    this.path = path;
    this.issue = issue;
  }
}

class MissingKey extends Base {
  _tag = "MissingKey";
  annotations;
  constructor(annotations) {
    super();
    this.annotations = annotations;
  }
}

class UnexpectedKey extends Base {
  _tag = "UnexpectedKey";
  ast;
  constructor(ast, input, options) {
    super(input, options);
    this.ast = ast;
  }
}

class Composite extends Base {
  _tag = "Composite";
  ast;
  issues;
  constructor(ast, issues, input, options) {
    super(input, options);
    this.ast = ast;
    this.issues = issues;
  }
}

class InvalidType extends Base {
  _tag = "InvalidType";
  ast;
  constructor(ast, input, options) {
    super(input, options);
    this.ast = ast;
  }
}

class InvalidValue extends Base {
  _tag = "InvalidValue";
  annotations;
  constructor(annotations, input, options) {
    super(input, options);
    this.annotations = annotations;
  }
}
class Forbidden extends Base {
  _tag = "Forbidden";
  annotations;
  constructor(annotations, input, options) {
    super(input, options);
    this.annotations = annotations;
  }
}

class AnyOf extends Base {
  _tag = "AnyOf";
  ast;
  issues;
  constructor(ast, issues, input, options) {
    super(input, options);
    this.ast = ast;
    this.issues = issues;
  }
}

class OneOf extends Base {
  _tag = "OneOf";
  ast;
  successes;
  constructor(ast, successes, input, options) {
    super(input, options);
    this.ast = ast;
    this.successes = successes;
  }
}
function makeFilterIssue(entry, input, options) {
  if (isIssue(entry)) {
    return entry;
  }
  if (typeof entry === "string") {
    return new InvalidValue({
      message: entry
    }, input, options);
  }
  const inner = typeof entry.issue === "string" ? new InvalidValue({
    message: entry.issue
  }, input, options) : entry.issue;
  return new Pointer(entry.path, inner);
}
function makeSingle(out, input, options) {
  if (out === undefined) {
    return;
  }
  if (typeof out === "boolean") {
    return out ? undefined : new InvalidValue(undefined, input, options);
  }
  return makeFilterIssue(out, input, options);
}
function normalizeFilterOutput(ast, out, input, options) {
  if (Array.isArray(out)) {
    if (!isReadonlyArrayNonEmpty(out)) {
      return;
    }
    return out.length === 1 ? makeFilterIssue(out[0], input, options) : new Composite(ast, map3(out, (entry) => makeFilterIssue(entry, input, options)), input, options);
  }
  return makeSingle(out, input, options);
}
var defaultLeafHook = (issue) => {
  const message = findMessage(issue);
  if (message !== undefined)
    return message;
  switch (issue._tag) {
    case "InvalidType":
      return getExpectedMessage(getExpected(issue.ast), issue);
    case "InvalidValue": {
      const expected = findExpected(issue);
      if (expected !== undefined)
        return getExpectedMessage(expected, issue);
      const input = formatInput(issue);
      return input === undefined ? "Expected a valid value" : `Invalid data ${input}`;
    }
    case "MissingKey":
      return "Missing key";
    case "UnexpectedKey": {
      const input = formatInput(issue);
      return input === undefined ? "Expected no excess property" : `Unexpected key with value ${input}`;
    }
    case "Forbidden":
      return "Forbidden operation";
    case "OneOf": {
      const input = formatInput(issue);
      return input === undefined ? "Expected exactly one member to match" : `Expected exactly one member to match the input ${input}`;
    }
  }
};
var defaultCheckHook = (issue) => findMessage(issue.issue) ?? findMessage(issue);
function formatInput(issue) {
  return hasInput(issue) ? format(issue.input) : undefined;
}
function findExpected(issue) {
  const expected = issue.annotations?.expected;
  return typeof expected === "string" ? expected : undefined;
}
function getExpectedMessage(expected, issue) {
  const input = formatInput(issue);
  return input === undefined ? `Expected ${expected}` : `Expected ${expected}, got ${input}`;
}
function formatCheck(check) {
  const expected = check.annotations?.expected;
  if (typeof expected === "string")
    return expected;
  switch (check._tag) {
    case "Filter":
      return "<filter>";
    case "FilterGroup":
      return check.checks.map((check) => formatCheck(check)).join(" & ");
  }
}
function makeFormatterDefault() {
  return (issue) => formatIssue(issue, "");
}
var defaultFormatter = /* @__PURE__ */ makeFormatterDefault();
function formatIssue(issue, path) {
  let message;
  switch (issue._tag) {
    case "Filter": {
      const annotated = defaultCheckHook(issue);
      if (annotated !== undefined) {
        message = annotated;
      } else {
        if (issue.issue._tag !== "InvalidValue") {
          return formatIssue(issue.issue, path);
        }
        const expected = findExpected(issue.issue);
        message = expected === undefined ? getExpectedMessage(formatCheck(issue.filter), issue) : getExpectedMessage(expected, issue.issue);
      }
      break;
    }
    case "Encoding":
      return formatIssue(issue.issue, path);
    case "Pointer":
      return formatIssue(issue.issue, path + formatPath(issue.path));
    case "Composite":
    case "AnyOf": {
      if (issue._tag === "Composite" || issue.issues.length > 0) {
        return issue.issues.map((issue) => formatIssue(issue, path)).join(`
`);
      }
      message = findMessage(issue) ?? getExpectedMessage(getExpected(issue.ast), issue);
      break;
    }
    default:
      message = defaultLeafHook(issue);
      break;
  }
  return path ? `${message}
  at ${path}` : message;
}
function findMessage(issue) {
  if (issue._tag === "Pointer")
    return;
  if (issue._tag === "Encoding")
    return findMessage(issue.issue);
  const annotations = issue._tag === "Filter" ? issue.filter.annotations : ("annotations" in issue) ? issue.annotations : issue.ast.annotations;
  const message = annotations?.[issue._tag === "MissingKey" ? "messageMissingKey" : issue._tag === "UnexpectedKey" ? "messageUnexpectedKey" : "message"];
  if (typeof message === "string")
    return message;
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/schema/cause.js
function getSchemaIssue(cause) {
  let issue;
  for (const reason of cause.reasons) {
    if (!isFailReason2(reason) || !isIssue(reason.error)) {
      return;
    }
    issue ??= reason.error;
  }
  return issue;
}
function getSchemaIssueOrThrow(cause, message) {
  const issue = getSchemaIssue(cause);
  if (issue === undefined) {
    throw new Error(message, {
      cause
    });
  }
  return issue;
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/SchemaGetter.js
class Getter extends Class {
  run;
  constructor(run) {
    super();
    this.run = run;
  }
  map(f) {
    return new Getter((oe, options) => this.run(oe, options).pipe(mapEager2(map(f))));
  }
  compose(other) {
    if (isPassthrough(this)) {
      return other;
    }
    if (isPassthrough(other)) {
      return this;
    }
    return new Getter((oe, options) => this.run(oe, options).pipe(flatMapEager2((ot) => other.run(ot, options))));
  }
}
function fail9(f) {
  return new Getter((oe, options) => fail6(f(oe, options)));
}
function forbidden(message) {
  return fail9((oe, options) => {
    const annotations = {
      message: message(oe)
    };
    return isSome2(oe) ? new Forbidden(annotations, oe.value, options) : new Forbidden(annotations);
  });
}
var passthrough_ = /* @__PURE__ */ new Getter(succeed5);
function isPassthrough(getter) {
  return getter.run === passthrough_.run;
}
function passthrough2() {
  return passthrough_;
}
function onSome(f) {
  return new Getter((oe, options) => isNone2(oe) ? succeedNone2 : f(oe.value, options));
}
function transform(f) {
  return transformOptional(map(f));
}
function transformOrFail(f) {
  return onSome((e, options) => f(e, options).pipe(mapEager2(some2)));
}
function transformOptional(f) {
  return new Getter((oe) => succeed5(f(oe)));
}
function withDefault(defaultValue) {
  return new Getter((o) => {
    const filtered = filter(o, isNotUndefined);
    return isSome2(filtered) ? succeed5(filtered) : mapEager2(defaultValue, some2);
  });
}
function String2() {
  return transform(globalThis.String);
}
function Number3() {
  return transform(globalThis.Number);
}
function parseJson(options) {
  return onSome((input, parseOptions) => try_3({
    try: () => some2(JSON.parse(input, options?.reviver)),
    catch: () => new InvalidValue({
      expected: "a valid JSON string"
    }, input, parseOptions)
  }));
}
function stringifyJson(options) {
  return onSome((input, parseOptions) => try_3({
    try: () => {
      const output = JSON.stringify(input, options?.replacer, options?.space);
      if (output === undefined) {
        throw new TypeError("Value cannot be represented as JSON");
      }
      return some2(output);
    },
    catch: () => new InvalidValue({
      expected: "a JSON-serializable value"
    }, input, parseOptions)
  }));
}
function encodeBase642() {
  return transform(encodeBase64);
}
function decodeBase642() {
  return transformOrFail((input, options) => mapErrorEager2(fromResult2(decodeBase64(input)), () => new InvalidValue({
    expected: "a valid Base64 string"
  }, input, options)));
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/SchemaTransformation.js
var TypeId13 = "~effect/SchemaTransformation/Transformation";

class Transformation {
  [TypeId13] = TypeId13;
  _tag = "Transformation";
  decode;
  encode;
  constructor(decode, encode) {
    this.decode = decode;
    this.encode = encode;
  }
  flip() {
    return new Transformation(this.encode, this.decode);
  }
  compose(other) {
    return new Transformation(this.decode.compose(other.decode), other.encode.compose(this.encode));
  }
}
function isTransformation(u) {
  return hasProperty(u, TypeId13) && u[TypeId13] === TypeId13;
}
var make11 = (options) => {
  if (isTransformation(options)) {
    return options;
  }
  return new Transformation(options.decode, options.encode);
};
function transformOrFail2(options) {
  return new Transformation(transformOrFail(options.decode), transformOrFail(options.encode));
}
function transform2(options) {
  return new Transformation(transform(options.decode), transform(options.encode));
}
var passthrough_2 = /* @__PURE__ */ new Transformation(/* @__PURE__ */ passthrough2(), /* @__PURE__ */ passthrough2());
function passthrough3() {
  return passthrough_2;
}
var numberFromString = /* @__PURE__ */ new Transformation(/* @__PURE__ */ Number3(), /* @__PURE__ */ String2());
var isJsonError = (input) => isObject(input) && typeof input["message"] === "string";
var decodeJsonError = (input) => {
  const hasCause = Object.hasOwn(input, "cause");
  const err = hasCause ? new Error(input.message, {
    cause: decodeDefect(input.cause)
  }) : new Error(input.message);
  if (typeof input.name === "string" && input.name !== "Error")
    err.name = input.name;
  if (typeof input.stack === "string")
    err.stack = input.stack;
  return err;
};
var encodeUnknownAsJson = (input) => {
  try {
    const json = formatJson(input);
    return json === undefined ? format(input) : JSON.parse(json);
  } catch {
    return format(input);
  }
};
var encodeJsonError = (input, options, encodeDefect) => {
  const encoded = {
    name: input.name,
    message: typeof input.message === "string" ? input.message : ""
  };
  if (options?.includeStack && typeof input.stack === "string") {
    encoded.stack = input.stack;
  }
  if (!options?.excludeCause && input.cause !== undefined) {
    encoded.cause = encodeDefect(input.cause);
  }
  return encoded;
};
var makeEncodeDefect = (options) => {
  const seen = new WeakSet;
  const encode = (input) => {
    if (isError(input)) {
      if (seen.has(input)) {
        return "[Circular]";
      }
      seen.add(input);
      const encoded = encodeJsonError(input, options, encode);
      seen.delete(input);
      return encoded;
    }
    return encodeUnknownAsJson(input);
  };
  return encode;
};
var decodeDefect = (input) => isJsonError(input) ? decodeJsonError(input) : input;
var defectFromJson = (options) => transform2({
  decode: decodeDefect,
  encode: makeEncodeDefect(options)
});
var urlFromString = /* @__PURE__ */ transformOrFail2({
  decode: (s, options) => URL.canParse(s) ? succeed5(new URL(s)) : fail6(new InvalidValue({
    expected: "a valid URL string"
  }, s, options)),
  encode: (url) => succeed5(url.href)
});
var uint8ArrayFromBase64String = /* @__PURE__ */ new Transformation(/* @__PURE__ */ decodeBase642(), /* @__PURE__ */ encodeBase642());
function fromJsonString(options) {
  return new Transformation(parseJson(options ?? {}), stringifyJson(options));
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/SchemaAST.js
function makeGuard(tag) {
  return (ast) => ast._tag === tag;
}
var isDeclaration = /* @__PURE__ */ makeGuard("Declaration");
var isNever2 = /* @__PURE__ */ makeGuard("Never");
var isLiteral = /* @__PURE__ */ makeGuard("Literal");
var isUniqueSymbol = /* @__PURE__ */ makeGuard("UniqueSymbol");
var isArrays = /* @__PURE__ */ makeGuard("Arrays");
var isObjects = /* @__PURE__ */ makeGuard("Objects");
var isUnion = /* @__PURE__ */ makeGuard("Union");
var isSuspend = /* @__PURE__ */ makeGuard("Suspend");

class Link {
  to;
  transformation;
  constructor(to, transformation) {
    this.to = to;
    this.transformation = transformation;
  }
}
var defaultParseOptions = {};

class Context {
  isOptional;
  isMutable;
  constructorDefault;
  annotations;
  constructor(isOptional, isMutable, constructorDefault = undefined, annotations = undefined) {
    this.isOptional = isOptional;
    this.isMutable = isMutable;
    this.constructorDefault = constructorDefault;
    this.annotations = annotations;
  }
}
var TypeId14 = "~effect/Schema";

class Base2 {
  [TypeId14] = TypeId14;
  annotations;
  checks;
  encoding;
  context;
  constructor(annotations = undefined, checks = undefined, encoding = undefined, context = undefined) {
    this.annotations = annotations;
    this.checks = checks;
    this.encoding = encoding;
    this.context = context;
  }
  toString() {
    return `<${this._tag}>`;
  }
}

class Declaration extends Base2 {
  _tag = "Declaration";
  typeParameters;
  run;
  encodingChecks;
  encodingRun;
  constructor(typeParameters, run, annotations, checks, encoding, context, encodingChecks, encodingRun) {
    super(annotations, checks, encoding, context);
    this.typeParameters = typeParameters;
    this.run = run;
    this.encodingChecks = encodingChecks;
    this.encodingRun = encodingRun;
  }
  getParser() {
    let run;
    return (input, options) => {
      if (input === missing)
        return missingExit;
      return (run ??= this.run(this.typeParameters))(input, this, options);
    };
  }
  _rebuild(recur, checks, encodingChecks, run, encodingRun) {
    const tps = mapOrSame(this.typeParameters, recur);
    return tps === this.typeParameters && checks === this.checks && encodingChecks === this.encodingChecks && run === this.run && encodingRun === this.encodingRun ? this : new Declaration(tps, run, this.annotations, checks, undefined, this.context, encodingChecks, encodingRun);
  }
  recur(recur) {
    return this._rebuild(recur, this.checks, this.encodingChecks, this.run, this.encodingRun);
  }
  flip(recur) {
    return this._rebuild(recur, this.encodingChecks, this.checks, this.encodingRun ?? this.run, this.run);
  }
  getExpected() {
    const expected = this.annotations?.expected;
    if (typeof expected === "string")
      return expected;
    return "<Declaration>";
  }
}

class Null extends Base2 {
  _tag = "Null";
  getParser() {
    return fromConst(this, null);
  }
  getExpected() {
    return "null";
  }
}
var null_ = /* @__PURE__ */ new Null;
class Undefined extends Base2 {
  _tag = "Undefined";
  getParser() {
    return fromConst(this, undefined);
  }
  toCodecJson() {
    return replaceEncoding(this, [undefinedToNull]);
  }
  getExpected() {
    return "undefined";
  }
}
var undefinedToNull = /* @__PURE__ */ new Link(null_, /* @__PURE__ */ new Transformation(/* @__PURE__ */ transform(() => {
  return;
}), /* @__PURE__ */ transform(() => null)));
var undefined_2 = /* @__PURE__ */ new Undefined;
class Unknown extends Base2 {
  _tag = "Unknown";
  getParser() {
    return fromRefinement(this, isUnknown);
  }
  getExpected() {
    return "unknown";
  }
}
var unknown = /* @__PURE__ */ new Unknown;
class Literal extends Base2 {
  _tag = "Literal";
  literal;
  constructor(literal, annotations, checks, encoding, context) {
    super(annotations, checks, encoding, context);
    if (typeof literal === "number" && !globalThis.Number.isFinite(literal)) {
      throw new Error(`A numeric literal must be finite, got ${format(literal)}`);
    }
    this.literal = literal;
  }
  getParser() {
    return fromConst(this, this.literal);
  }
  matchPart(s, _options) {
    return s === globalThis.String(this.literal) ? this.literal : undefined;
  }
  toCodecJson() {
    return typeof this.literal === "bigint" ? literalToString(this) : this;
  }
  toCodecStringTree() {
    return typeof this.literal === "string" ? this : literalToString(this);
  }
  getExpected() {
    return typeof this.literal === "string" ? JSON.stringify(this.literal) : globalThis.String(this.literal);
  }
}
function literalToString(ast) {
  const literalAsString = globalThis.String(ast.literal);
  return replaceEncoding(ast, [new Link(new Literal(literalAsString), new Transformation(transform(() => ast.literal), transform(() => literalAsString)))]);
}

class String3 extends Base2 {
  _tag = "String";
  getParser() {
    return fromRefinement(this, isString);
  }
  matchPart(s, options) {
    const checks = this.checks;
    return checks && !options.disableChecks && collectIssues(checks, s, undefined, this, options) ? undefined : s;
  }
  getExpected() {
    return "string";
  }
}
var string2 = /* @__PURE__ */ new String3;

class Number4 extends Base2 {
  _tag = "Number";
  getParser() {
    return fromRefinement(this, isNumber);
  }
  matchKey(s, options) {
    return this._match(isStringNumberRegExp, s, options);
  }
  matchPart(s, options) {
    return this._match(isStringFiniteRegExp, s, options);
  }
  _match(regexp, s, options) {
    if (!regexp.test(s))
      return;
    const value = globalThis.Number(s);
    if (options.disableChecks || !this.checks)
      return value;
    return collectIssues(this.checks, value, undefined, this, options) ? undefined : value;
  }
  toCodecJson() {
    if (this.checks && (hasCheck(this.checks, "effect/schema/isFinite") || hasCheck(this.checks, "effect/schema/isInt"))) {
      return this;
    }
    return replaceEncoding(this, [numberToJson]);
  }
  toCodecStringTree() {
    if (this.toCodecJson() === this) {
      return replaceEncoding(this, [finiteToString]);
    }
    return replaceEncoding(this, [numberToString]);
  }
  getExpected() {
    return "number";
  }
}
function hasCheck(checks, id) {
  return checks.some((check) => check.annotations?.representation?.id === id || check._tag === "FilterGroup" && hasCheck(check.checks, id));
}
var number2 = /* @__PURE__ */ new Number4;

class Boolean2 extends Base2 {
  _tag = "Boolean";
  getParser() {
    return fromRefinement(this, isBoolean);
  }
  getExpected() {
    return "boolean";
  }
}
var boolean = /* @__PURE__ */ new Boolean2;
class Arrays extends Base2 {
  _tag = "Arrays";
  isMutable;
  elements;
  rest;
  encodingChecks;
  constructor(isMutable, elements, rest, annotations, checks, encoding, context, encodingChecks) {
    super(annotations, checks, encoding, context);
    this.isMutable = isMutable;
    this.elements = elements;
    this.rest = rest;
    this.encodingChecks = encodingChecks;
    let hasOptional = false;
    for (let i = 0;i < elements.length; i++) {
      if (isOptional(elements[i])) {
        hasOptional = true;
      } else if (hasOptional) {
        throw new Error("A required element cannot follow an optional element. ts(1257)");
      }
    }
    if (hasOptional && rest.length > 1) {
      throw new Error("A required element cannot follow an optional element. ts(1257)");
    }
    for (let i = 1;i < rest.length; i++) {
      if (isOptional(rest[i])) {
        throw new Error("An optional element cannot follow a rest element. ts(1266)");
      }
    }
  }
  getParser(compile, compileConstructorDefault = compile) {
    const ast = this;
    let elements;
    let rest;
    const elementLen = ast.elements.length;
    const tailLen = Math.max(0, ast.rest.length - 1);
    function getParser(tailThreshold, index) {
      if (index < elementLen) {
        return elements[index];
      } else if (index >= tailThreshold) {
        return rest[index - tailThreshold + 1];
      }
      return rest[0];
    }
    return fnUntracedEager2(function* (input, options) {
      if (input === missing) {
        return missing;
      }
      if (!Array.isArray(input)) {
        return yield* fail6(new InvalidType(ast, input, options));
      }
      if (!elements) {
        elements = ast.elements.map((ast) => ({
          ast,
          parser: compileConstructorDefault(ast)
        }));
        rest = ast.rest.map((ast) => ({
          ast,
          parser: compileConstructorDefault(ast)
        }));
      }
      const len = input.length;
      const state = {
        ast,
        getParser,
        input,
        len,
        tailThreshold: Math.max(elementLen, len - tailLen),
        output: new globalThis.Array(len),
        issues: undefined,
        options
      };
      const concurrency = resolveConcurrency(options?.concurrency);
      const eff = parseArray(state, input, {
        concurrency: concurrency?.concurrency,
        end: ast.rest.length === 0 ? elementLen : Math.max(len, elementLen + tailLen)
      });
      if (eff)
        yield* eff;
      if (ast.rest.length === 0 && len > elementLen) {
        for (let i = elementLen;i <= len - 1; i++) {
          const unexpected = new UnexpectedKey(ast, input[i], options);
          const issue = new Pointer([i], unexpected);
          if (options.errors === "all") {
            if (state.issues)
              state.issues.push(issue);
            else
              state.issues = [issue];
          } else {
            return yield* fail6(new Composite(ast, [issue], input, options));
          }
        }
      }
      if (state.issues) {
        return yield* fail6(new Composite(ast, state.issues, input, options));
      }
      return state.output;
    });
  }
  _rebuild(recur, checks, encodingChecks) {
    const elements = mapOrSame(this.elements, recur);
    const rest = mapOrSame(this.rest, recur);
    return elements === this.elements && rest === this.rest && checks === this.checks && encodingChecks === this.encodingChecks ? this : new Arrays(this.isMutable, elements, rest, this.annotations, checks, undefined, this.context, encodingChecks);
  }
  recur(recur) {
    return this._rebuild(recur, this.checks, this.encodingChecks);
  }
  flip(recur) {
    return this._rebuild(recur, this.encodingChecks, this.checks);
  }
  getExpected() {
    return "array";
  }
}
var parseArray = /* @__PURE__ */ iterateEager()({
  onItem(s, item, i) {
    const value = i < s.len ? item : missing;
    return s.getParser(s.tailThreshold, i).parser(value, s.options);
  },
  step(s, item, exit, i) {
    if (exit._tag === "Failure") {
      return wrapPropertyKeyIssue(s, s.ast, i, exit);
    }
    const value = exit === sameExit ? item : exit[args];
    if (value !== missing) {
      s.output[i] = value;
    } else {
      const p = s.getParser(s.tailThreshold, i);
      if (isOptional(p.ast))
        return;
      const issue = new Pointer([i], new MissingKey(p.ast.context?.annotations));
      if (s.options.errors === "all") {
        if (s.issues)
          s.issues.push(issue);
        else
          s.issues = [issue];
      } else {
        return fail5(new Composite(s.ast, [issue], s.input, s.options));
      }
    }
  }
});
var resolveConcurrency = (value) => {
  value = value === "unbounded" ? Infinity : value ?? 1;
  return value > 1 ? {
    concurrency: value
  } : undefined;
};
var wrapPropertyKeyIssue = (s, ast, key, exit) => {
  if (exit.cause.reasons.length === 0) {
    return exit;
  }
  const issue = getSchemaIssue(exit.cause);
  if (issue === undefined) {
    return failCause2(map6(exit.cause, (issue) => new Composite(ast, [new Pointer([key], issue)], s.input, s.options)));
  }
  const pointer = new Pointer([key], issue);
  if (s.options.errors === "all") {
    if (s.issues)
      s.issues.push(pointer);
    else
      s.issues = [pointer];
  } else {
    return fail5(new Composite(ast, [pointer], s.input, s.options));
  }
};
var FINITE_PATTERN = "[+-]?\\d*\\.?\\d+(?:[Ee][+-]?\\d+)?";
function getIndexSignatureKeys(input, parameter, options = defaultParseOptions) {
  let stringKeys;
  let symbolKeys;
  function go(parameter) {
    switch (parameter._tag) {
      case "String":
      case "TemplateLiteral":
        return (stringKeys ??= Object.keys(input)).filter((k) => parameter.matchPart(k, options) !== undefined);
      case "Number":
        return (stringKeys ??= Object.keys(input)).filter((k) => parameter.matchKey(k, options) !== undefined);
      case "Symbol":
        return (symbolKeys ??= Object.getOwnPropertySymbols(input)).filter((k) => parameter.matchKey(k, options) !== undefined);
      case "Union":
        return [...new Set(parameter.types.flatMap(go))];
      default:
        return [];
    }
  }
  return go(parameterFromPropertyKey(toEncoded(parameter)));
}

class PropertySignature {
  name;
  type;
  constructor(name, type) {
    this.name = name;
    this.type = type;
  }
}
function isIndexSignatureParameterSide(ast) {
  switch (ast._tag) {
    case "String":
    case "Number":
    case "Symbol":
    case "TemplateLiteral":
      return true;
    case "Union":
      return ast.types.every(isIndexSignatureParameterSide);
    default:
      return false;
  }
}
function isIndexSignatureParameter(ast) {
  return isIndexSignatureParameterSide(ast) && isIndexSignatureParameterSide(toEncoded(ast));
}

class IndexSignature {
  parameter;
  type;
  constructor(parameter, type) {
    if (!isIndexSignatureParameter(parameter)) {
      throw new Error(`Invalid index signature parameter ${parameter._tag}`);
    }
    this.parameter = parameter;
    this.type = type;
    if (isOptional(type) && !containsUndefined(type)) {
      throw new Error("Cannot use `Schema.optionalKey` with index signatures, use `Schema.optional` instead.");
    }
  }
}

class Objects extends Base2 {
  _tag = "Objects";
  propertySignatures;
  indexSignatures;
  encodingChecks;
  constructor(propertySignatures, indexSignatures, annotations, checks, encoding, context, encodingChecks) {
    super(annotations, checks, encoding, context);
    this.propertySignatures = propertySignatures;
    this.indexSignatures = indexSignatures;
    this.encodingChecks = encodingChecks;
    const duplicates = propertySignatures.map((ps) => ps.name).filter((name, i, arr) => arr.indexOf(name) !== i);
    if (duplicates.length > 0) {
      throw new Error(`Duplicate identifiers: ${JSON.stringify(duplicates)}. ts(2300)`);
    }
  }
  getParser(compile, compileConstructorDefault = compile) {
    const ast = this;
    const expectedKeys = [];
    for (const ps of ast.propertySignatures) {
      expectedKeys.push(ps.name);
    }
    const hasProperties = expectedKeys.length;
    const indexCount = ast.indexSignatures.length;
    let expectedKeysSet = hasProperties && indexCount ? new Set(expectedKeys) : undefined;
    if (!hasProperties && !indexCount) {
      return fromRefinement(ast, isNotNullish);
    }
    let properties;
    let indexes;
    const finishIndex = (s, key, k2, inputValue, exitValue) => {
      if (exitValue._tag === "Failure") {
        return wrapPropertyKeyIssue(s, ast, key, exitValue) ?? void_2;
      }
      const value = exitValue === sameExit ? inputValue : exitValue[args];
      if (k2 !== missing && value !== missing) {
        if (hasProperties && (expectedKeysSet.has(key) || expectedKeysSet.has(k2)))
          return void_2;
        assignProperty(s.out, k2, value);
      }
      return void_2;
    };
    const parseIndex = (s, key, index, exitKey) => {
      if (!exitKey) {
        const eff = index.parserKey(key, s.options);
        if (!effectIsExit(eff)) {
          return flatMap2(exit2(eff), (exit) => parseIndex(s, key, index, exit));
        }
        exitKey = eff;
      }
      if (exitKey._tag === "Failure") {
        return wrapPropertyKeyIssue(s, ast, key, exitKey) ?? void_2;
      }
      const k2 = exitKey === sameExit ? key : exitKey[args];
      const inputValue = s.input[key];
      const result = index.parserValue(inputValue, s.options);
      return effectIsExit(result) ? finishIndex(s, key, k2, inputValue, result) : flatMap2(exit2(result), (exit) => finishIndex(s, key, k2, inputValue, exit));
    };
    const parseStringIndex = (s, key, index) => {
      const inputValue = s.input[key];
      const result = index.parserValue(inputValue, s.options);
      return effectIsExit(result) ? finishIndex(s, key, key, inputValue, result) : flatMap2(exit2(result), (exit) => finishIndex(s, key, key, inputValue, exit));
    };
    const parseIndexes = indexCount ? iterateEager()({
      onItem: (s, [key, index]) => parseIndex(s, key, index),
      step: (_s, _, exit) => exit._tag === "Failure" ? exit : undefined
    }) : undefined;
    const compileMembers = () => {
      if (!properties) {
        properties = ast.propertySignatures.map((ps) => ({
          parser: compileConstructorDefault(ps.type),
          name: ps.name,
          type: ps.type
        }));
        indexes = indexCount ? ast.indexSignatures.map((is) => ({
          is,
          parserKey: compile(parameterFromPropertyKey(is.parameter)),
          parserValue: compileConstructorDefault(is.type)
        })) : undefined;
      }
      return properties;
    };
    const fallback = fnUntracedEager2(function* (input, options) {
      if (input === missing) {
        return missing;
      }
      if (!(typeof input === "object" && input !== null && !Array.isArray(input))) {
        return yield* fail6(new InvalidType(ast, input, options));
      }
      compileMembers();
      const record = input;
      const out = {};
      const state = {
        ast,
        input: record,
        out,
        issues: undefined,
        options
      };
      const errorsAllOption = options.errors === "all";
      const onExcessPropertyError = options.onExcessProperty === "error";
      const onExcessPropertyPreserve = options.onExcessProperty === "preserve";
      let inputKeys;
      if (!indexCount && (onExcessPropertyError || onExcessPropertyPreserve)) {
        expectedKeysSet ??= new Set(expectedKeys);
        inputKeys = Reflect.ownKeys(record);
        for (let i = 0;i < inputKeys.length; i++) {
          const key = inputKeys[i];
          if (!expectedKeysSet.has(key)) {
            if (onExcessPropertyError) {
              const unexpected = new UnexpectedKey(ast, record[key], options);
              const issue = new Pointer([key], unexpected);
              if (errorsAllOption) {
                if (state.issues) {
                  state.issues.push(issue);
                } else {
                  state.issues = [issue];
                }
                continue;
              } else {
                return yield* fail6(new Composite(ast, [issue], input, options));
              }
            } else {
              assignProperty(out, key, record[key]);
            }
          }
        }
      }
      const concurrency = resolveConcurrency(options?.concurrency);
      if (hasProperties) {
        const eff = parseProperties(state, properties, concurrency);
        if (eff)
          yield* eff;
      }
      if (indexCount && !concurrency) {
        for (let i = 0;i < indexCount; i++) {
          const index = indexes[i];
          const parse = index.is.parameter === string2 ? parseStringIndex : parseIndex;
          const keys = index.is.parameter === string2 ? Object.keys(record) : getIndexSignatureKeys(record, index.is.parameter, options);
          for (let j = 0;j < keys.length; j++) {
            const eff = parse(state, keys[j], index);
            if (!effectIsExit(eff))
              yield* eff;
            else if (eff._tag === "Failure")
              return yield* eff;
          }
        }
      } else if (parseIndexes) {
        const keyPairs = empty2();
        for (let i = 0;i < indexCount; i++) {
          const index = indexes[i];
          const keys = getIndexSignatureKeys(record, index.is.parameter, options);
          for (let j = 0;j < keys.length; j++) {
            keyPairs.push([keys[j], index]);
          }
        }
        const eff = parseIndexes(state, keyPairs, concurrency);
        if (eff)
          yield* eff;
      }
      if (state.issues) {
        return yield* fail6(new Composite(ast, state.issues, input, options));
      }
      if (options.propertyOrder === "original") {
        const keys = (inputKeys ?? Reflect.ownKeys(record)).concat(expectedKeys);
        const preserved = {};
        for (const key of keys) {
          if (Object.hasOwn(out, key)) {
            assignProperty(preserved, key, out[key]);
          }
        }
        return preserved;
      }
      return out;
    });
    if (indexCount)
      return fallback;
    const resume = (state, index, pending) => {
      const property = properties[index];
      return flatMap2(exit2(pending), (exit) => {
        const terminal = stepProperty(state, property, exit);
        if (terminal)
          return terminal;
        const done = () => succeed7(state.out);
        const eff = parseProperties(state, properties.slice(index + 1));
        return eff ? flatMapEager2(eff, done) : done();
      });
    };
    return (input, options) => {
      if (input === missing)
        return missingExit;
      if (options.errors === "all" || options.onExcessProperty !== undefined || options.propertyOrder === "original" || options.concurrency !== undefined) {
        return fallback(input, options);
      }
      if (!(typeof input === "object" && input !== null && !Array.isArray(input))) {
        return fail6(new InvalidType(ast, input, options));
      }
      const props = compileMembers();
      const record = input;
      const out = {};
      const state = {
        ast,
        input: record,
        out,
        issues: undefined,
        options
      };
      try {
        for (let index = 0;index < props.length; index++) {
          const property = props[index];
          const name = property.name;
          const hasKey = Object.hasOwn(record, name);
          const value = hasKey ? record[name] : missing;
          const exit = property.parser(value, options);
          if (!effectIsExit(exit)) {
            return resume(state, index, exit);
          }
          if (exit === sameExit) {
            if (hasKey)
              assignProperty(out, name, value);
            continue;
          }
          const terminal = stepProperty(state, property, exit);
          if (terminal)
            return terminal;
        }
      } catch (error) {
        return die2(error);
      }
      return succeed7(out);
    };
  }
  _rebuild(recur, recurParameter, checks, encodingChecks) {
    const props = mapOrSame(this.propertySignatures, (ps) => {
      const t = recur(ps.type);
      return t === ps.type ? ps : new PropertySignature(ps.name, t);
    });
    const indexes = mapOrSame(this.indexSignatures, (is) => {
      const p = recurParameter(is.parameter);
      const t = recur(is.type);
      return p === is.parameter && t === is.type ? is : new IndexSignature(p, t);
    });
    return props === this.propertySignatures && indexes === this.indexSignatures && checks === this.checks && encodingChecks === this.encodingChecks ? this : new Objects(props, indexes, this.annotations, checks, undefined, this.context, encodingChecks);
  }
  flip(recur) {
    return this._rebuild(recur, recur, this.encodingChecks, this.checks);
  }
  recur(recur, recurParameter = recur) {
    return this._rebuild(recur, recurParameter, this.checks, this.encodingChecks);
  }
  getExpected() {
    if (this.propertySignatures.length === 0 && this.indexSignatures.length === 0)
      return "object | array";
    return "object";
  }
}
function stepProperty(s, p, exit) {
  if (exit._tag === "Failure") {
    return wrapPropertyKeyIssue(s, s.ast, p.name, exit);
  }
  if (exit === sameExit)
    return;
  const value = exit[args];
  if (value !== missing) {
    assignProperty(s.out, p.name, value);
    return;
  }
  delete s.out[p.name];
  if (!isOptional(p.type)) {
    const issue = new Pointer([p.name], new MissingKey(p.type.context?.annotations));
    if (s.options.errors === "all") {
      if (s.issues)
        s.issues.push(issue);
      else
        s.issues = [issue];
      return;
    } else {
      return fail5(new Composite(s.ast, [issue], s.input, s.options));
    }
  }
}
var parseProperties = /* @__PURE__ */ iterateEager()({
  onItem(s, p) {
    if (!Object.hasOwn(s.input, p.name)) {
      return p.parser(missing, s.options);
    }
    const value = s.input[p.name];
    assignProperty(s.out, p.name, value);
    return p.parser(value, s.options);
  },
  step: stepProperty
});
function combineChecks(a, b) {
  if (!a)
    return b;
  if (!b)
    return a;
  return [...a, ...b];
}
function struct(fields, checks, annotations) {
  return new Objects(Reflect.ownKeys(fields).map((key) => {
    return new PropertySignature(key, fields[key].ast);
  }), [], annotations, checks);
}
function getAST(self) {
  return self.ast;
}
function tuple(elements, checks = undefined) {
  return new Arrays(false, elements.map((e) => e.ast), [], undefined, checks);
}
function union2(members, mode, checks) {
  return new Union(members.map(getAST), mode, undefined, checks);
}
var toCandidate = /* @__PURE__ */ memoizeIdempotent((ast) => {
  while (true) {
    if (isSuspend(ast))
      return unknown;
    const encoding = ast.encoding;
    if (!encoding) {
      return ast.recur?.(toCandidate, identity) ?? ast;
    }
    if (encoding.some((link) => link.transformation._tag === "Middleware" && link.transformation.decode !== identity))
      return unknown;
    ast = encoding[encoding.length - 1].to;
  }
});
function getCandidateTypes(ast) {
  switch (ast._tag) {
    case "Null":
      return ["null"];
    case "Undefined":
      return ["undefined"];
    case "String":
    case "TemplateLiteral":
      return ["string"];
    case "Number":
      return ["number"];
    case "Boolean":
      return ["boolean"];
    case "Symbol":
    case "UniqueSymbol":
      return ["symbol"];
    case "BigInt":
      return ["bigint"];
    case "Arrays":
      return ["array"];
    case "ObjectKeyword":
      return ["object", "array", "function"];
    case "Objects":
      return ast.propertySignatures.length || ast.indexSignatures.length ? ["object"] : ["string", "number", "boolean", "symbol", "bigint", "object", "array", "function"];
    case "Enum":
      return Array.from(new Set(ast.enums.map(([, v]) => typeof v)));
    case "Literal":
      return [typeof ast.literal];
    case "Union":
      return Array.from(new Set(ast.types.flatMap(getCandidateTypes)));
    default:
      return ["null", "undefined", "string", "number", "boolean", "symbol", "bigint", "object", "array", "function"];
  }
}
function collectSentinels(ast) {
  switch (ast._tag) {
    default:
      return [];
    case "Declaration": {
      const s = ast.annotations?.[SENTINELS_ANNOTATION_KEY];
      return Array.isArray(s) ? s : [];
    }
    case "Objects":
      return ast.propertySignatures.flatMap((ps) => {
        const type = ps.type;
        if (!isOptional(type)) {
          if (isLiteral(type)) {
            return [{
              key: ps.name,
              literal: type.literal
            }];
          }
          if (isUniqueSymbol(type)) {
            return [{
              key: ps.name,
              literal: type.symbol
            }];
          }
        }
        return [];
      });
    case "Arrays":
      return ast.elements.flatMap((e, i) => {
        if (!isOptional(e)) {
          if (isLiteral(e)) {
            return [{
              key: i,
              literal: e.literal
            }];
          }
          if (isUniqueSymbol(e)) {
            return [{
              key: i,
              literal: e.symbol
            }];
          }
        }
        return [];
      });
    case "Union": {
      if (ast.types.length === 0)
        return [];
      const members = ast.types.map((type) => collectSentinels(toCandidate(type)));
      return members[0].filter((s) => members.every((sentinels) => sentinels.some((o) => o.key === s.key && o.literal === s.literal)));
    }
    case "Suspend":
      return collectSentinels(ast.thunk());
  }
}
var candidateIndexCache = /* @__PURE__ */ new WeakMap;
var emptyCandidates = /* @__PURE__ */ Object.freeze([]);
function getIndex(types) {
  let index = candidateIndexCache.get(types);
  if (index)
    return index;
  let bySentinel;
  let sentinelCandidateCount = 0;
  let otherwise;
  let literalCandidates;
  let onlyLiterals = true;
  for (let i = 0;i < types.length; i++) {
    const a = types[i];
    const encoded = toCandidate(a);
    if (isNever2(encoded))
      continue;
    if (onlyLiterals) {
      if (isLiteral(encoded) || isUniqueSymbol(encoded)) {
        literalCandidates ??= new Map;
        const literal = isLiteral(encoded) ? encoded.literal : encoded.symbol;
        let arr = literalCandidates.get(literal);
        if (!arr)
          literalCandidates.set(literal, arr = []);
        arr.push(a);
      } else {
        onlyLiterals = false;
      }
    }
    const sentinels = collectSentinels(encoded);
    if (sentinels.length) {
      bySentinel ??= new Map;
      sentinelCandidateCount++;
      for (const {
        key,
        literal
      } of sentinels) {
        let entry = bySentinel.get(key);
        if (!entry)
          bySentinel.set(key, entry = [new Map, new Set]);
        entry[1].add(i);
        let indexes = entry[0].get(literal);
        if (!indexes)
          entry[0].set(literal, indexes = new Set);
        indexes.add(i);
      }
    } else {
      otherwise ??= {};
      const candidateTypes = getCandidateTypes(encoded);
      for (const t of candidateTypes)
        (otherwise[t] ??= []).push(i);
    }
  }
  if (onlyLiterals && literalCandidates) {
    literalCandidates.forEach(Object.freeze);
    index = (input) => literalCandidates.get(input) ?? emptyCandidates;
  } else if (bySentinel?.size === 1 && !otherwise) {
    const [key, [byValue]] = bySentinel.entries().next().value;
    const candidates = byValue;
    for (const [literal, indexes] of byValue) {
      candidates.set(literal, Object.freeze(Array.from(indexes, (index) => types[index])));
    }
    index = (input, isConstructor) => {
      if (isObjectKeyword(input)) {
        const value = Object.hasOwn(input, key) ? input[key] : undefined;
        if (value !== undefined)
          return candidates.get(value) ?? emptyCandidates;
        if (isConstructor)
          return types;
      }
      return emptyCandidates;
    };
  } else if (bySentinel) {
    let commonSentinel;
    for (const entry of bySentinel) {
      if ((!commonSentinel || entry[1][0].size > commonSentinel[1][0].size) && entry[1][1].size === sentinelCandidateCount) {
        commonSentinel = entry;
      }
    }
    index = (input, isConstructor) => {
      const runtimeType = input === null ? "null" : Array.isArray(input) ? "array" : typeof input;
      const base = otherwise?.[runtimeType] ?? emptyCandidates;
      if (!isObjectKeyword(input))
        return base.map((i) => types[i]);
      const selected = new Set(base);
      let directKey;
      if (commonSentinel) {
        const [key, [byValue]] = commonSentinel;
        const hasKey = Object.hasOwn(input, key);
        const value = hasKey ? input[key] : undefined;
        if (hasKey && (!isConstructor || value !== undefined)) {
          const match = byValue.get(value);
          if (!match)
            return base.map((i) => types[i]);
          for (const i of match)
            selected.add(i);
          directKey = key;
        }
      }
      if (directKey === undefined) {
        for (const [key, [byValue, all]] of bySentinel) {
          const hasKey = Object.hasOwn(input, key);
          const value = hasKey ? input[key] : undefined;
          if (hasKey && (!isConstructor || value !== undefined)) {
            const match = byValue.get(value);
            if (match) {
              for (const i of match)
                selected.add(i);
            }
          } else if (isConstructor) {
            for (const i of all)
              selected.add(i);
          }
        }
      }
      for (const [key, [byValue, all]] of bySentinel) {
        if (key === directKey)
          continue;
        const hasKey = Object.hasOwn(input, key);
        const value = hasKey ? input[key] : undefined;
        if (hasKey && (!isConstructor || value !== undefined)) {
          const match = byValue.get(value);
          for (const i of selected) {
            if (all.has(i) && !match?.has(i))
              selected.delete(i);
          }
        }
      }
      return Array.from(selected).sort((a, b) => a - b).map((i) => types[i]);
    };
  } else {
    index = (input) => {
      const runtimeType = input === null ? "null" : Array.isArray(input) ? "array" : typeof input;
      return (otherwise?.[runtimeType] ?? emptyCandidates).map((i) => types[i]).filter(filterLiterals(input));
    };
  }
  candidateIndexCache.set(types, index);
  return index;
}
function filterLiterals(input) {
  return (ast) => {
    const encoded = toCandidate(ast);
    return encoded._tag === "Literal" ? encoded.literal === input : encoded._tag === "UniqueSymbol" ? encoded.symbol === input : true;
  };
}
function getCandidates(input, types, isConstructor = false) {
  return getIndex(types)(input, isConstructor);
}

class Union extends Base2 {
  _tag = "Union";
  types;
  mode;
  encodingChecks;
  constructor(types, mode, annotations, checks, encoding, context, encodingChecks) {
    super(annotations, checks, encoding, context);
    this.types = types;
    this.mode = mode;
    this.encodingChecks = encodingChecks;
  }
  getParser(compile, compileConstructorDefault) {
    const ast = this;
    return (input, options) => {
      if (input === missing) {
        return missingExit;
      }
      const candidates = getCandidates(input, ast.types, compileConstructorDefault !== undefined);
      if (candidates.length === 1) {
        const result = compile(candidates[0])(input, options);
        if (result._tag === "Success")
          return result;
        return effectIsExit(result) ? failSingleUnionCandidate(ast, result.cause, input, options) : catchCause2(result, (cause) => failSingleUnionCandidate(ast, cause, input, options));
      }
      const state = {
        ast,
        compile,
        input,
        out: undefined,
        successes: ast.mode === "oneOf" ? [] : undefined,
        issues: undefined,
        options
      };
      const concurrency = resolveConcurrency(options?.concurrency);
      const eff = parseUnion(state, candidates, concurrency ? {
        ...concurrency,
        orderedStep: true
      } : undefined);
      if (!eff) {
        if (state.out)
          return state.out;
        return fail6(new AnyOf(ast, state.issues ?? [], input, options));
      }
      return flatMapEager2(eff, (_) => {
        if (state.out === sameExit)
          return succeed5(input);
        if (state.out)
          return state.out;
        return fail6(new AnyOf(ast, state.issues ?? [], input, options));
      });
    };
  }
  _rebuild(recur, checks, encodingChecks) {
    const types = mapOrSame(this.types, recur);
    return types === this.types && checks === this.checks && encodingChecks === this.encodingChecks ? this : new Union(types, this.mode, this.annotations, checks, undefined, this.context, encodingChecks);
  }
  recur(recur) {
    return this._rebuild(recur, this.checks, this.encodingChecks);
  }
  flip(recur) {
    return this._rebuild(recur, this.encodingChecks, this.checks);
  }
  matchPart(s, options) {
    for (const type of this.types) {
      const out = type.matchPart(s, options);
      if (out !== undefined)
        return out;
    }
    return;
  }
  getExpected(getExpected) {
    const expected = this.annotations?.expected;
    if (typeof expected === "string")
      return expected;
    if (this.types.length === 0)
      return "never";
    const types = this.types.map((type) => {
      const encoded = toEncoded(type);
      switch (encoded._tag) {
        case "Arrays": {
          const literals = encoded.elements.filter(isLiteral);
          if (literals.length > 0) {
            return `${formatIsMutable(encoded.isMutable)}[ ${literals.map((e) => getExpected(e) + formatIsOptional(e.context?.isOptional)).join(", ")}, ... ]`;
          }
          break;
        }
        case "Objects": {
          const literals = encoded.propertySignatures.filter((ps) => isLiteral(ps.type));
          if (literals.length > 0) {
            return `{ ${literals.map((ps) => `${formatIsMutable(ps.type.context?.isMutable)}${formatPropertyKey(ps.name)}${formatIsOptional(ps.type.context?.isOptional)}: ${getExpected(ps.type)}`).join(", ")}, ... }`;
          }
          break;
        }
      }
      return getExpected(encoded);
    });
    return Array.from(new Set(types)).join(" | ");
  }
}
function failSingleUnionCandidate(ast, cause, input, options) {
  const issue = getSchemaIssue(cause);
  if (!issue)
    return failCause2(cause);
  return fail5(new AnyOf(ast, [issue], input, options));
}
var parseUnion = /* @__PURE__ */ iterateEager()({
  onItem(s, ast) {
    const parser = s.compile(ast);
    return parser(s.input, s.options);
  },
  step(s, candidate, exit) {
    if (exit._tag === "Failure") {
      const issue = getSchemaIssue(exit.cause);
      if (issue === undefined) {
        return exit;
      }
      if (s.issues)
        s.issues.push(issue);
      else
        s.issues = [issue];
    } else {
      if (s.out && s.successes) {
        s.successes.push(candidate);
        return fail5(new OneOf(s.ast, s.successes, s.input, s.options));
      }
      s.out = exit;
      if (s.successes) {
        s.successes.push(candidate);
      } else {
        return void_2;
      }
    }
  }
});
var nonFiniteLiterals = /* @__PURE__ */ new Union([/* @__PURE__ */ new Literal("Infinity"), /* @__PURE__ */ new Literal("-Infinity"), /* @__PURE__ */ new Literal("NaN")], "anyOf");
function formatIsMutable(isMutable) {
  return isMutable ? "" : "readonly ";
}
function formatIsOptional(isOptional) {
  return isOptional ? "?" : "";
}
function memoizeThunk(f) {
  let done = false;
  let a;
  return () => {
    if (done) {
      return a;
    }
    a = f();
    done = true;
    return a;
  };
}

class Suspend extends Base2 {
  _tag = "Suspend";
  thunk;
  constructor(thunk, annotations, checks, encoding, context) {
    if (checks) {
      throw new Error("Cannot add checks to Suspend");
    }
    super(annotations, undefined, encoding, context);
    this.thunk = memoizeThunk(thunk);
  }
  getParser(compile) {
    let parser;
    return (input, options) => (parser ??= compile(this.thunk()))(input, options);
  }
  recur(recur) {
    return new Suspend(() => recur(this.thunk()), this.annotations, undefined, undefined, this.context);
  }
  getExpected(getExpected) {
    return getExpected(this.thunk());
  }
}

class Filter2 extends Class {
  _tag = "Filter";
  run;
  annotations;
  aborted;
  constructor(run, annotations = undefined, aborted = false) {
    super();
    this.run = run;
    this.annotations = annotations;
    this.aborted = aborted;
  }
  annotate(annotations) {
    return new Filter2(this.run, {
      ...this.annotations,
      ...annotations
    }, this.aborted);
  }
  abort() {
    return new Filter2(this.run, this.annotations, true);
  }
  and(other, annotations) {
    return new FilterGroup([this, other], annotations);
  }
}

class FilterGroup extends Class {
  _tag = "FilterGroup";
  checks;
  annotations;
  constructor(checks, annotations = undefined) {
    super();
    this.checks = checks;
    this.annotations = annotations;
  }
  annotate(annotations) {
    return new FilterGroup(this.checks, {
      ...this.annotations,
      ...annotations
    });
  }
  and(other, annotations) {
    return new FilterGroup([this, other], annotations);
  }
}
function makeFilter(filter, annotations, aborted = false) {
  return new Filter2((input, ast, options) => normalizeFilterOutput(ast, filter(input, ast, options), input, options), annotations, aborted);
}
function makeFilterByGuard(is, annotations) {
  return new Filter2((input, _ast, options) => is(input) ? undefined : new InvalidValue(undefined, input, options), annotations, true);
}
function isFinite(annotations) {
  return makeFilter((n) => globalThis.Number.isFinite(n), {
    expected: "a finite number",
    representation: {
      id: "effect/schema/isFinite",
      payload: null
    },
    toJsonSchema: () => ({
      type: "number"
    }),
    toCode: () => ({
      runtime: "Schema.isFinite()"
    }),
    arbitrary: {
      constraint: {
        noInfinity: true,
        noNaN: true
      }
    },
    ...annotations
  });
}
var finite = /* @__PURE__ */ appendChecks(number2, [/* @__PURE__ */ isFinite()]);
var numberToJson = /* @__PURE__ */ new Link(/* @__PURE__ */ new Union([finite, nonFiniteLiterals], "anyOf"), /* @__PURE__ */ new Transformation(/* @__PURE__ */ Number3(), /* @__PURE__ */ transform((n) => globalThis.Number.isFinite(n) ? n : globalThis.String(n))));
function isPattern(regExp, annotations) {
  const source = regExp.source;
  const pattern = new globalThis.RegExp(source, regExp.flags);
  return makeFilter((s) => {
    pattern.lastIndex = 0;
    return pattern.test(s);
  }, {
    expected: `a string matching the RegExp ${source}`,
    representation: {
      id: "effect/schema/isPattern",
      payload: {
        source,
        flags: regExp.flags
      }
    },
    toJsonSchema: () => ({
      pattern: source
    }),
    arbitrary: {
      constraint: {
        patterns: [regExp.source]
      }
    },
    ...annotations
  });
}
function modifyOwnPropertyDescriptors(ast, f) {
  const d = Object.getOwnPropertyDescriptors(ast);
  f(d);
  return Object.create(Object.getPrototypeOf(ast), d);
}
var contextOwners = /* @__PURE__ */ new WeakMap;
function getContextOwner(ast) {
  return contextOwners.get(ast) ?? ast;
}
function replaceEncoding(ast, encoding) {
  if (ast.encoding === encoding) {
    return ast;
  }
  return modifyOwnPropertyDescriptors(ast, (d) => {
    d.encoding.value = encoding;
  });
}
function replaceContext(ast, context) {
  if (ast.context === context) {
    return ast;
  }
  const owner = getContextOwner(ast);
  if (owner.context === context) {
    return owner;
  }
  const out = modifyOwnPropertyDescriptors(ast, (d) => {
    d.context.value = context;
  });
  contextOwners.set(out, owner);
  return out;
}
function annotate(ast, annotations) {
  if (ast.checks) {
    const last = ast.checks[ast.checks.length - 1];
    return replaceChecks(ast, append(ast.checks.slice(0, -1), last.annotate(annotations)));
  }
  return modifyOwnPropertyDescriptors(ast, (d) => {
    d.annotations.value = {
      ...d.annotations.value,
      ...annotations
    };
  });
}
function replaceChecks(ast, checks) {
  if (ast._tag === "Suspend" && checks) {
    throw new Error("Cannot add checks to Suspend");
  }
  if (ast.checks === checks) {
    return ast;
  }
  return modifyOwnPropertyDescriptors(ast, (d) => {
    d.checks.value = checks;
  });
}
function appendChecks(ast, checks) {
  return replaceChecks(ast, combineChecks(ast.checks, checks));
}
function mapLink(link, f) {
  const to = f(link.to);
  return to === link.to ? link : new Link(to, link.transformation);
}
function updateLastLink(encoding, f) {
  const links = encoding;
  const last = links[links.length - 1];
  const out = mapLink(last, f);
  return out === last ? encoding : append(encoding.slice(0, encoding.length - 1), out);
}
function applyToLastLink(f) {
  return (ast) => ast.encoding ? replaceEncoding(ast, updateLastLink(ast.encoding, f)) : ast;
}
function applyToSelfOrLastLinkEncodingIdempotent(f, options) {
  function out(ast) {
    if (ast.encoding) {
      const last = ast.encoding[ast.encoding.length - 1];
      return options?.stopAt?.(last) ? ast : replaceEncoding(ast, updateLastLink(ast.encoding, out));
    }
    return f(ast);
  }
  return memoizeIdempotent(out);
}
function appendTransformation(from, transformation, to) {
  const link = new Link(from, transformation);
  return replaceEncoding(to, to.encoding ? [...to.encoding, link] : [link]);
}
function brand(ast, brand) {
  const existing = resolveBrands(ast);
  const brands = existing ? [...existing, brand] : [brand];
  return annotate(ast, {
    brands
  });
}
function mapOrSame(as, f) {
  let changed = false;
  const out = new Array(as.length);
  for (let i = 0;i < as.length; i++) {
    const a = as[i];
    const fa = f(a);
    if (fa !== a) {
      changed = true;
    }
    out[i] = fa;
  }
  return changed ? out : as;
}
function annotateKey(ast, annotations) {
  const context = ast.context ? new Context(ast.context.isOptional, ast.context.isMutable, ast.context.constructorDefault, {
    ...ast.context.annotations,
    ...annotations
  }) : new Context(false, false, undefined, annotations);
  return replaceContext(ast, context);
}
var optionalKey = /* @__PURE__ */ memoizeIdempotent((ast) => {
  const context = ast.context ? ast.context.isOptional === false ? new Context(true, ast.context.isMutable, ast.context.constructorDefault, ast.context.annotations) : ast.context : new Context(true, false);
  return optionalKeyLastLink(replaceContext(ast, context));
});
var optionalKeyLastLink = /* @__PURE__ */ applyToLastLink(optionalKey);
var optional = /* @__PURE__ */ memoize((ast) => optionalKey(new Union([ast, undefined_2], "anyOf")));
function withConstructorDefault(ast, defaultValue) {
  const transformation = new Transformation(withDefault(defaultValue), passthrough2());
  const constructorDefault = new Link(unknown, transformation);
  const context = ast.context ? new Context(ast.context.isOptional, ast.context.isMutable, constructorDefault, ast.context.annotations) : new Context(false, false, constructorDefault);
  return replaceContext(ast, context);
}
function decodeTo(from, to, transformation) {
  return appendTransformation(from, transformation, to);
}
function parseParameter(ast) {
  const literals = [];
  const parameters = [];
  function go(ast) {
    switch (ast._tag) {
      case "Literal":
        if (isPropertyKey(ast.literal)) {
          literals.push(ast.literal);
        }
        return;
      case "UniqueSymbol":
        literals.push(ast.symbol);
        return;
      case "Never":
        return;
      case "Union":
        for (let i = 0;i < ast.types.length; i++) {
          go(ast.types[i]);
        }
        return;
      default:
        parameters.push(ast);
    }
  }
  go(ast);
  return {
    literals,
    parameters
  };
}
function record(key, value) {
  const {
    literals,
    parameters: indexSignatures
  } = parseParameter(key);
  return new Objects(literals.map((literal) => new PropertySignature(literal, value)), indexSignatures.map((parameter) => new IndexSignature(parameter, value)));
}
function isOptional(ast) {
  return ast.context?.isOptional ?? false;
}
function isStructuralCheck(check) {
  return check.annotations?.[STRUCTURAL_ANNOTATION_KEY] === true || check._tag === "FilterGroup" && check.checks.every(isStructuralCheck);
}
function extractStructuralChecks(checks) {
  function extract(check) {
    if (isStructuralCheck(check))
      return [check];
    return check._tag === "FilterGroup" ? check.checks.flatMap(extract) : [];
  }
  const out = checks.flatMap(extract);
  return isArrayNonEmpty2(out) ? out : undefined;
}
var toType = /* @__PURE__ */ memoizeIdempotent((ast) => {
  if (ast.encoding) {
    return toType(replaceEncoding(ast, undefined));
  }
  const out = ast;
  const type = out.recur?.(toType) ?? out;
  const encodingChecks = type.encodingChecks;
  if (encodingChecks) {
    const checks = type === ast ? encodingChecks : isArrays(type) || isObjects(type) || isDeclaration(type) && type.typeParameters.length > 0 ? extractStructuralChecks(encodingChecks) : undefined;
    return modifyOwnPropertyDescriptors(type, (d) => {
      d.encodingChecks.value = undefined;
      d.checks.value = combineChecks(type.checks, checks);
    });
  }
  return type;
});
var toEncoded = /* @__PURE__ */ memoizeIdempotent((ast) => {
  return toType(flip2(ast));
});
function flipEncoding(ast, encoding) {
  const links = encoding;
  const len = links.length;
  const last = links[len - 1];
  const ls = [new Link(flip2(replaceEncoding(ast, undefined)), links[0].transformation.flip())];
  for (let i = 1;i < len; i++) {
    ls.unshift(new Link(flip2(links[i - 1].to), links[i].transformation.flip()));
  }
  const to = flip2(last.to);
  if (to.encoding) {
    return replaceEncoding(to, [...to.encoding, ...ls]);
  } else {
    return replaceEncoding(to, ls);
  }
}
var flip2 = /* @__PURE__ */ memoize((ast) => {
  if (ast.encoding) {
    return flipEncoding(ast, ast.encoding);
  }
  const out = ast;
  return out.flip?.(flip2) ?? out.recur?.(flip2) ?? out;
});
function containsUndefined(ast) {
  switch (ast._tag) {
    case "Undefined":
      return true;
    case "Union":
      return ast.types.some(containsUndefined);
    default:
      return false;
  }
}
function fromConst(ast, value) {
  const succeed = succeed7(value);
  return (input, options) => {
    if (input === missing)
      return missingExit;
    if (input === value)
      return succeed;
    return fail6(new InvalidType(ast, input, options));
  };
}
function fromRefinement(ast, refinement) {
  return (input, options) => {
    if (input === missing)
      return missingExit;
    if (refinement(input))
      return sameExit;
    return fail6(new InvalidType(ast, input, options));
  };
}
var parameterFromPropertyKey = /* @__PURE__ */ applyToSelfOrLastLinkEncodingIdempotent((ast) => {
  switch (ast._tag) {
    default:
      return ast;
    case "Number":
      return ast.toCodecStringTree();
    case "Union":
      return ast.recur(parameterFromPropertyKey);
  }
});
var isStringFiniteRegExp = /* @__PURE__ */ new globalThis.RegExp(`^${FINITE_PATTERN}$`);
var isStringNumberRegExp = /* @__PURE__ */ new globalThis.RegExp(`^(?:${FINITE_PATTERN}|Infinity|-Infinity|NaN)$`);
function isStringFinite(annotations) {
  return isPattern(isStringFiniteRegExp, {
    expected: "a string representing a finite number",
    representation: {
      id: "effect/schema/isStringFinite",
      payload: null
    },
    toJsonSchema: () => ({
      pattern: isStringFiniteRegExp.source
    }),
    ...annotations
  });
}
var finiteString = /* @__PURE__ */ appendChecks(string2, [/* @__PURE__ */ isStringFinite()]);
var finiteToString = /* @__PURE__ */ new Link(finiteString, numberFromString);
var numberToString = /* @__PURE__ */ new Link(/* @__PURE__ */ new Union([finiteString, nonFiniteLiterals], "anyOf"), numberFromString);
var BIGINT_PATTERN = "-?\\d+";
var isStringBigIntRegExp = /* @__PURE__ */ new globalThis.RegExp(`^${BIGINT_PATTERN}$`);
var REGEXP_PATTERN = "Symbol\\((.*)\\)";
var isStringSymbolRegExp = /* @__PURE__ */ new globalThis.RegExp(`^${REGEXP_PATTERN}$`);
function collectIssues(checks, value, issues, ast, options) {
  for (let i = 0;i < checks.length; i++) {
    const check = checks[i];
    if (check._tag === "FilterGroup") {
      issues = collectIssues(check.checks, value, issues, ast, options);
      if (issues && (options.errors !== "all" || issues[issues.length - 1].filter.aborted)) {
        return issues;
      }
    } else {
      const issue = check.run(value, ast, options);
      if (issue) {
        const filter = new Filter(check, issue, value, options);
        if (issues)
          issues.push(filter);
        else
          issues = [filter];
        if (options.errors !== "all" || check.aborted) {
          return issues;
        }
      }
    }
  }
  return issues;
}
function getConstructorDescriptor(ast) {
  if (!isDeclaration(ast))
    return;
  const getDescriptor = ast.annotations?.[CONSTRUCTOR_ANNOTATION_KEY];
  return isFunction(getDescriptor) ? getDescriptor(ast.typeParameters) : undefined;
}
function isJsonLeaf(u) {
  return u === null || typeof u === "string" || typeof u === "boolean" || typeof u === "number" && globalThis.Number.isFinite(u);
}
function isStringTreeLeaf(u) {
  return u === undefined || typeof u === "string";
}
function isTree(u, isLeaf) {
  const cache = new WeakMap;
  const stack = [];
  outer:
    while (true) {
      if (typeof u !== "object" || u === null) {
        if (!isLeaf(u)) {
          return false;
        }
      } else {
        const value = u;
        const cached = cache.get(value);
        if (cached === false) {
          return false;
        }
        if (cached === undefined) {
          const isArray = Array.isArray(value);
          if (!isArray) {
            const prototype = Object.getPrototypeOf(value);
            if (prototype !== null && prototype !== Object.prototype && Object.getPrototypeOf(prototype) !== null) {
              return false;
            }
          }
          cache.set(value, false);
          stack.push({
            value,
            keys: isArray ? value.length : Object.keys(value),
            index: 0
          });
        }
      }
      while (stack.length > 0) {
        const frame = stack[stack.length - 1];
        const keys = frame.keys;
        if (typeof keys === "number") {
          if (frame.index < keys) {
            u = frame.value[frame.index++];
            continue outer;
          }
        } else if (frame.index < keys.length) {
          u = frame.value[keys[frame.index++]];
          continue outer;
        }
        cache.set(frame.value, true);
        stack.pop();
      }
      return true;
    }
}
function isJson(u) {
  return isTree(u, isJsonLeaf);
}
var Json = /* @__PURE__ */ new Declaration([], () => (input, ast, options) => isJson(input) ? sameExit : fail6(new InvalidType(ast, input, options)), {
  representation: {
    id: "effect/schema/Json",
    payload: null
  },
  expected: "JSON value",
  toCodecJson: () => {
    return;
  },
  toCodecStringTree: () => unknownToStringTree,
  toArbitrary: () => (fc) => fc.jsonValue()
});
function isStringTree(u) {
  return isTree(u, isStringTreeLeaf);
}
var StringTree = /* @__PURE__ */ new Declaration([], () => (input, ast, options) => isStringTree(input) ? sameExit : fail6(new InvalidType(ast, input, options)), {
  expected: "StringTree",
  toCodecStringTree: () => {
    return;
  }
});
var unknownToStringTree = /* @__PURE__ */ new Link(StringTree, /* @__PURE__ */ passthrough3());

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/SchemaParser.js
function makeEffect(schema) {
  const parser = runWithCompiler(constructorCompiler, toType(schema.ast));
  return (input, options) => {
    return parser(input, options?.disableChecks ? options?.parseOptions ? {
      ...options.parseOptions,
      disableChecks: true
    } : {
      disableChecks: true
    } : options?.parseOptions);
  };
}
function makeOption(schema) {
  const parser = makeEffect(schema);
  return (input, options) => {
    const exit = runSyncExit2(parser(input, options));
    if (isSuccess3(exit)) {
      return some2(exit.value);
    }
    getSchemaIssueOrThrow(exit.cause, "Option adapter can only return none for schema issues");
    return none2();
  };
}
function make12(schema) {
  const parser = makeEffect(schema);
  return (input, options) => {
    const exit = runSyncExit2(parser(input, options));
    if (isSuccess3(exit)) {
      return exit.value;
    }
    const issue = getSchemaIssueOrThrow(exit.cause, "Constructor adapter can only throw schema issues");
    throw new Error("Schema validation failed", {
      cause: issue
    });
  };
}
function is(schema) {
  return _is(schema.ast);
}
function _is(ast) {
  const parser = asExit(run(toType(ast)));
  return (input) => {
    const exit = parser(input, defaultParseOptions);
    if (isSuccess3(exit)) {
      return true;
    }
    getSchemaIssueOrThrow(exit.cause, "Type guard adapter can only return false for schema issues");
    return false;
  };
}
function decodeUnknownEffect(schema, options) {
  const parser = run(schema.ast);
  return options === undefined ? parser : (input, overrideOptions) => parser(input, mergeParseOptions(options, overrideOptions));
}
function decodeUnknownOption(schema, options) {
  return asOption(decodeUnknownEffect(schema, options));
}
function encodeUnknownEffect(schema, options) {
  const parser = run(flip2(schema.ast));
  return options === undefined ? parser : (input, overrideOptions) => parser(input, mergeParseOptions(options, overrideOptions));
}
var mergeParseOptions = (options, overrideOptions) => overrideOptions ? {
  ...options,
  ...overrideOptions
} : options;
var getValue = (value) => {
  if (value === missing) {
    return fail6(new InvalidValue);
  }
  return succeed5(value);
};
function run(ast) {
  return runWithCompiler(normalCompiler, ast);
}
function runWithCompiler(compiler, ast) {
  let parser;
  return (input, options) => {
    const result = (parser ??= compiler(ast))(input, options ?? defaultParseOptions);
    if (result === sameExit) {
      return succeed5(input);
    }
    if (!effectIsExit(result)) {
      return flatMapEager2(result, getValue);
    }
    return result[args] === missing ? getValue(missing) : result;
  };
}
function asExit(parser) {
  return (input, options) => runSyncExit2(parser(input, options));
}
function asOption(parser) {
  const parserExit = asExit(parser);
  return (input, options) => {
    const exit = parserExit(input, options);
    if (isSuccess3(exit)) {
      return some2(exit.value);
    }
    getSchemaIssueOrThrow(exit.cause, "Option adapter can only return none for schema issues");
    return none2();
  };
}
var normalCompiler = /* @__PURE__ */ memoize((ast) => makeParser(ast, normalCompiler));
var constructorCompiler = /* @__PURE__ */ memoize((ast) => makeParser(ast, constructorCompiler, compileConstructorDefault));
var compileDefaulted = /* @__PURE__ */ memoize((ast) => makeParser(ast, constructorCompiler, compileConstructorDefault, ast.context?.constructorDefault));
function compileConstructorDefault(ast) {
  return ast.context?.constructorDefault ? compileDefaulted(ast) : constructorCompiler(ast);
}
function applyTransformation(result, current, transformation, options) {
  let transformed;
  if (effectIsExit(result) && result._tag === "Success") {
    const optional = toOption(result === sameExit ? current : result[args]);
    transformed = transformation._tag === "Transformation" ? transformation.decode.run(optional, options) : transformation.decode(succeed7(optional), options);
  } else if (transformation._tag === "Transformation") {
    transformed = flatMapEager2(result, (value) => transformation.decode.run(toOption(value), options));
  } else {
    transformed = transformation.decode(mapEager2(result, toOption), options);
  }
  return effectIsExit(transformed) && transformed._tag === "Success" ? fromOptionExit(transformed[args]) : flatMapEager2(transformed, fromOptionExit);
}
function makeConstructorParser(descriptor, compile) {
  let sourceParser;
  return (input, options) => {
    if (input === missing)
      return missingExit;
    if (descriptor.isConstructed(input))
      return sameExit;
    const result = (sourceParser ??= compile(descriptor.link.to))(input, options);
    return applyTransformation(result, input, descriptor.link.transformation, options);
  };
}
function makeParser(ast, compile, compileConstructorDefault, constructorDefault) {
  const descriptor = compileConstructorDefault ? getConstructorDescriptor(ast) : undefined;
  const parser = descriptor ? makeConstructorParser(descriptor, compile) : ast.getParser(compile, compileConstructorDefault);
  const checks = ast.checks;
  const links = constructorDefault ? ast.encoding ? [...ast.encoding, constructorDefault] : [constructorDefault] : ast.encoding;
  const encodingChecks = ast.encodingChecks;
  const astOptions = (checks ? checks[checks.length - 1].annotations : ast.annotations)?.["parseOptions"];
  if (!links && !checks && !encodingChecks) {
    if (!astOptions) {
      return parser;
    }
    return (input, options) => parser(input, mergeParseOptions(options, astOptions));
  }
  let encodingParsers;
  const parseLocal = (input, options) => {
    let result = parser(input, options);
    if (encodingChecks && !options.disableChecks) {
      if (effectIsExit(result)) {
        if (result._tag === "Success") {
          const output = result === sameExit ? input : result[args];
          if (input !== missing && output !== missing) {
            const issues = collectIssues(encodingChecks, input, undefined, ast, options);
            if (issues) {
              result = fail6(new Composite(ast, issues, input, options));
            }
          }
        }
      } else {
        result = flatMap2(result, (value) => {
          if (input !== missing && value !== missing) {
            const issues = collectIssues(encodingChecks, input, undefined, ast, options);
            if (issues) {
              return fail6(new Composite(ast, issues, input, options));
            }
          }
          return succeed5(value);
        });
      }
    }
    if (checks && !options.disableChecks) {
      if (effectIsExit(result)) {
        if (result._tag === "Success") {
          const value = result === sameExit ? input : result[args];
          if (value === missing)
            return result;
          const issues = collectIssues(checks, value, undefined, ast, options);
          if (issues) {
            result = fail6(new Composite(ast, issues, value, options));
          }
        }
      } else {
        result = flatMap2(result, (value) => {
          if (value !== missing) {
            const issues = collectIssues(checks, value, undefined, ast, options);
            if (issues) {
              return fail6(new Composite(ast, issues, value, options));
            }
          }
          return succeed5(value);
        });
      }
    }
    return result;
  };
  if (!links) {
    return astOptions ? (input, options) => parseLocal(input, mergeParseOptions(options, astOptions)) : parseLocal;
  }
  return (input, options) => {
    if (astOptions) {
      options = mergeParseOptions(options, astOptions);
    }
    const parsers = encodingParsers ??= links.map((link) => compile(link.to));
    let current = input;
    let result = parsers[parsers.length - 1](input, options);
    for (let i = links.length - 1;i >= 0; i--) {
      result = applyTransformation(result, current, links[i].transformation, options);
      if (i !== 0) {
        const next = parsers[i - 1];
        if (result._tag === "Success") {
          current = result[args];
          result = next(current, options);
        } else {
          result = flatMapEager2(result, (value) => {
            const nextResult = next(value, options);
            return nextResult === sameExit ? succeed7(value) : nextResult;
          });
        }
      }
    }
    if (result._tag === "Success") {
      const value = result[args];
      const local = parseLocal(value, options);
      return local === sameExit ? result : local;
    }
    result = catchCause2(result, (cause) => failCauseSync2(() => map6(cause, (issue) => new Encoding(ast, issue, input, options))));
    return flatMapEager2(result, (value) => {
      const local = parseLocal(value, options);
      return local === sameExit ? succeed7(value) : local;
    });
  };
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/schema/schema.js
var TypeId15 = "~effect/Schema/Schema";
var SchemaProto = {
  [TypeId15]: TypeId15,
  pipe() {
    return pipeArguments(this, arguments);
  },
  annotate(annotations) {
    return this.rebuild(annotate(this.ast, annotations));
  },
  annotateKey(annotations) {
    return this.rebuild(annotateKey(this.ast, annotations));
  },
  check(...checks) {
    return this.rebuild(appendChecks(this.ast, checks));
  }
};
function make13(ast, options) {
  function Schema() {}
  const self = Object.defineProperties(Object.setPrototypeOf(Schema, SchemaProto), Object.getOwnPropertyDescriptors({
    ...options
  }));
  self.ast = ast;
  self.rebuild = (ast) => make13(ast, options);
  self.makeEffect = makeEffect(self);
  self.make = make12(self);
  self.makeOption = makeOption(self);
  return self;
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Struct.js
var lambda = (f) => f;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/internal/redacted.js
var redactedRegistry = /* @__PURE__ */ new WeakMap;

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Redacted.js
var TypeId16 = "~effect/data/Redacted";
var isRedacted = (u) => hasProperty(u, TypeId16);
var make14 = (value, options) => {
  const self = Object.create(Proto2);
  if (options?.label) {
    self.label = options.label;
  }
  redactedRegistry.set(self, value);
  return self;
};
var Proto2 = {
  [TypeId16]: {
    _A: (_) => _
  },
  label: undefined,
  ...PipeInspectableProto,
  toJSON() {
    return this.toString();
  },
  toString() {
    return `<redacted${isString(this.label) ? ":" + this.label : ""}>`;
  },
  [symbol]() {
    return hash(redactedRegistry.get(this));
  },
  [symbol2](that) {
    return isRedacted(that) && equals(redactedRegistry.get(this), redactedRegistry.get(that));
  }
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/Schema.js
var TypeId17 = TypeId15;
function declareConstructor() {
  return (typeParameters, run, annotations) => {
    return make15(new Declaration(typeParameters.map(getAST), (typeParameters) => run(typeParameters.map((ast) => make15(ast))), annotations));
  };
}
function declare(is, annotations) {
  return declareConstructor()([], () => (input, ast, options) => is(input) ? succeed5(input) : fail6(new InvalidType(ast, input, options)), annotations);
}
function annotate2(annotations) {
  return (self) => self.annotate(annotations);
}
var SchemaErrorTypeId = "~effect/SchemaError/SchemaError";

class SchemaError extends (/* @__PURE__ */ TaggedError2("SchemaError")) {
  [SchemaErrorTypeId] = SchemaErrorTypeId;
  constructor(issue) {
    const stackTraceLimit = getStackTraceLimit();
    setStackTraceLimit(0);
    try {
      super({
        issue
      });
    } finally {
      setStackTraceLimit(stackTraceLimit);
    }
  }
  get message() {
    return defaultFormatter(this.issue);
  }
  toString() {
    return `SchemaError(${this.message})`;
  }
}
function isSchemaError(u) {
  return hasProperty(u, SchemaErrorTypeId) && u[SchemaErrorTypeId] === SchemaErrorTypeId;
}
var is2 = is;
function decodeUnknownEffect2(schema, options) {
  const parser = decodeUnknownEffect(schema, options);
  return (input, options) => {
    return fromIssueEffect(parser(input, options));
  };
}
function fromIssueEffect(self) {
  if (effectIsExit(self)) {
    return fromIssueExit(self);
  }
  return catchCause2(self, (cause) => failCauseSync2(() => map6(cause, (issue) => new SchemaError(issue))));
}
function getSchemaErrorOrThrow(cause, message) {
  let schemaError;
  for (const reason of cause.reasons) {
    if (!isFailReason2(reason) || !isSchemaError(reason.error)) {
      throw new globalThis.Error(message, {
        cause
      });
    }
    schemaError ??= reason.error;
  }
  if (schemaError === undefined) {
    throw new globalThis.Error(message, {
      cause
    });
  }
  return schemaError;
}
function runSchemaErrorSync(self) {
  const exit = runSyncExit2(self);
  if (isSuccess3(exit)) {
    return exit.value;
  }
  throw getSchemaErrorOrThrow(exit.cause, "Sync adapter can only throw schema errors");
}
function fromIssueExit(exit) {
  return isSuccess3(exit) ? exit : failCause2(map6(exit.cause, (issue) => new SchemaError(issue)));
}
var decodeUnknownOption2 = decodeUnknownOption;
function decodeUnknownSync(schema, options) {
  const parser = decodeUnknownEffect2(schema, options);
  return (input, options) => {
    return runSchemaErrorSync(parser(input, options));
  };
}
function encodeUnknownEffect2(schema, options) {
  const parser = encodeUnknownEffect(schema, options);
  return (input, options) => {
    return fromIssueEffect(parser(input, options));
  };
}
function encodeUnknownSync(schema, options) {
  const parser = encodeUnknownEffect2(schema, options);
  return (input, options) => {
    return runSchemaErrorSync(parser(input, options));
  };
}
var encodeSync2 = encodeUnknownSync;
var make15 = make13;
function isSchema(u) {
  return hasProperty(u, TypeId17) && u[TypeId17] === TypeId17;
}
var optionalKey2 = /* @__PURE__ */ lambda((schema) => make15(optionalKey(schema.ast), {
  schema
}));
var optional2 = /* @__PURE__ */ lambda((self) => {
  const schema = UndefinedOr(self);
  return make15(optional(self.ast), {
    schema
  });
});
var toType2 = /* @__PURE__ */ lambda((schema) => make15(toType(schema.ast), {
  schema
}));
function Literal2(literal) {
  const out = make15(new Literal(literal), {
    literal,
    transform(to) {
      return out.pipe(decodeTo2(Literal2(to), {
        decode: transform(() => to),
        encode: transform(() => literal)
      }));
    }
  });
  return out;
}
var Unknown2 = /* @__PURE__ */ make15(unknown);
var Null2 = /* @__PURE__ */ make15(null_);
var Undefined2 = /* @__PURE__ */ make15(undefined_2);
var String4 = /* @__PURE__ */ make15(string2);
var Number5 = /* @__PURE__ */ make15(number2);
var Boolean3 = /* @__PURE__ */ make15(boolean);
function makeStruct(ast, fields) {
  return make15(ast, {
    fields,
    mapFields(f, options) {
      const fields = f(this.fields);
      return makeStruct(struct(fields, options?.unsafePreserveChecks ? this.ast.checks : undefined), fields);
    }
  });
}
function Struct(fields) {
  return makeStruct(struct(fields, undefined), fields);
}
function Record(key, value) {
  return make15(record(key.ast, value.ast), {
    key,
    value
  });
}
function makeTuple(ast, elements) {
  return make15(ast, {
    elements,
    mapElements(f, options) {
      const elements = f(this.elements);
      return makeTuple(tuple(elements, options?.unsafePreserveChecks ? this.ast.checks : undefined), elements);
    }
  });
}
function Tuple2(elements) {
  return makeTuple(tuple(elements), elements);
}
var ArraySchema = /* @__PURE__ */ lambda((schema) => make15(new Arrays(false, [], [schema.ast]), {
  value: schema
}));
var NonEmptyArray = /* @__PURE__ */ lambda((schema) => make15(new Arrays(false, [schema.ast], [schema.ast]), {
  value: schema
}));
function makeUnion(ast, members) {
  return make15(ast, {
    members,
    mapMembers(f, options) {
      const members = f(this.members);
      return makeUnion(union2(members, this.ast.mode, options?.unsafePreserveChecks ? this.ast.checks : undefined), members);
    }
  });
}
function Union2(members, options) {
  return makeUnion(union2(members, options?.mode ?? "anyOf", undefined), members);
}
function Literals(literals) {
  const members = literals.map(Literal2);
  return make15(union2(members, "anyOf", undefined), {
    literals,
    members,
    mapMembers(f) {
      return Union2(f(this.members));
    },
    pick(literals) {
      return Literals(literals);
    },
    transform(to) {
      return Union2(members.map((member, index) => member.transform(to[index])));
    }
  });
}
var NullOr = /* @__PURE__ */ lambda((self) => Union2([self, Null2]));
var UndefinedOr = /* @__PURE__ */ lambda((self) => Union2([self, Undefined2]));
function suspend5(f) {
  return make15(new Suspend(() => f().ast));
}
function refine(refinement, annotations) {
  return (schema) => make15(appendChecks(schema.ast, [makeFilterByGuard(refinement, annotations)]), {
    schema
  });
}
function brand2(identifier) {
  return (schema) => make15(brand(schema.ast, identifier), {
    schema,
    identifier
  });
}
function decodeTo2(to, transformation) {
  return (from) => {
    return make15(decodeTo(from.ast, to.ast, transformation ? make11(transformation) : passthrough3()), {
      from,
      to
    });
  };
}
function withConstructorDefault2(defaultValue) {
  return (schema) => make15(withConstructorDefault(schema.ast, defaultValue), {
    schema
  });
}
function tag(literal) {
  return Literal2(literal).pipe(withConstructorDefault2(succeed5(literal)));
}
function TaggedStruct(value, fields) {
  return Struct({
    _tag: tag(value),
    ...fields
  });
}
function toTaggedUnion(tag) {
  return (self) => {
    const cases = {};
    const discriminants = [];
    const discriminantKeys = new Set;
    const guards = {};
    const isAnyOf = (keys) => (value) => keys.includes(value[tag]);
    walk(self);
    return Object.assign(self, {
      cases,
      discriminants,
      isAnyOf,
      guards,
      match,
      matchOrElse
    });
    function walk(schema) {
      const ast = schema.ast;
      if (isUnion(ast) && "members" in schema && globalThis.Array.isArray(schema.members) && schema.members.every(isSchema)) {
        return schema.members.forEach(walk);
      }
      const sentinels = collectSentinels(ast);
      if (sentinels.length > 0) {
        const literal = sentinels.find((s) => s.key === tag)?.literal;
        if (isPropertyKey(literal)) {
          const key = typeof literal === "number" ? globalThis.String(literal) : literal;
          if (discriminantKeys.has(key)) {
            throw new globalThis.Error(`Duplicate discriminant: ${globalThis.String(literal)}`);
          }
          discriminantKeys.add(key);
          discriminants.push(literal);
          assignProperty(cases, literal, schema);
          assignProperty(guards, literal, is2(toType2(schema)));
          return;
        }
      }
      throw new globalThis.Error("No literal or unique symbol found");
    }
    function match() {
      if (arguments.length === 1) {
        const cases = arguments[0];
        return function(value) {
          const key = value[tag];
          const handler = Object.hasOwn(cases, key) ? cases[key] : undefined;
          return handler(value);
        };
      }
      const value = arguments[0];
      const cases = arguments[1];
      const key = value[tag];
      const handler = Object.hasOwn(cases, key) ? cases[key] : undefined;
      return handler(value);
    }
    function matchOrElse() {
      if (arguments.length === 2) {
        const cases = arguments[0];
        const orElse = arguments[1];
        return function(value) {
          const key = value[tag];
          const handler = Object.hasOwn(cases, key) ? cases[key] ?? orElse : orElse;
          return handler(value);
        };
      }
      const value = arguments[0];
      const cases = arguments[1];
      const orElse = arguments[2];
      const key = value[tag];
      const handler = Object.hasOwn(cases, key) ? cases[key] ?? orElse : orElse;
      return handler(value);
    }
  };
}
function instanceOf(constructor, annotations) {
  return declare((u) => u instanceof constructor, annotations);
}
function link() {
  return (encodeTo, transformation) => {
    return new Link(encodeTo.ast, make11(transformation));
  };
}
var makeFilter2 = makeFilter;
function isPattern2(regExp, annotations) {
  const source = regExp.source;
  const flags = regExp.flags;
  const runtimeRegExp = flags === "" ? `new RegExp(${format(source)})` : `new RegExp(${format(source)}, ${format(flags)})`;
  return isPattern(regExp, {
    toCode: () => ({
      runtime: `Schema.isPattern(${runtimeRegExp})`
    }),
    ...annotations
  });
}
function isBase64(annotations) {
  const regExp = /^([0-9a-zA-Z+/]{4})*(([0-9a-zA-Z+/]{2}==)|([0-9a-zA-Z+/]{3}=))?$/;
  return isPattern2(regExp, {
    expected: "a base64 encoded string",
    representation: {
      id: "effect/schema/isBase64",
      payload: null
    },
    toJsonSchema: () => ({
      pattern: regExp.source
    }),
    toCode: () => ({
      runtime: "Schema.isBase64()"
    }),
    ...annotations
  });
}
function makeIsGreaterThan(options) {
  const gt = isGreaterThan(options.order);
  const formatter = options.formatter ?? format;
  return (exclusiveMinimum, annotations) => {
    return makeFilter2((input) => gt(input, exclusiveMinimum), {
      expected: `a value greater than ${formatter(exclusiveMinimum)}`,
      arbitrary: {
        constraint: {
          ordered: {
            order: options.order,
            minimum: exclusiveMinimum,
            exclusiveMinimum: true
          }
        }
      },
      ...options.annotate?.(exclusiveMinimum),
      ...annotations
    });
  };
}
function makeIsGreaterThanOrEqualTo(options) {
  const gte = isGreaterThanOrEqualTo(options.order);
  const formatter = options.formatter ?? format;
  return (minimum, annotations) => {
    return makeFilter2((input) => gte(input, minimum), {
      expected: `a value greater than or equal to ${formatter(minimum)}`,
      arbitrary: {
        constraint: {
          ordered: {
            order: options.order,
            minimum
          }
        }
      },
      ...options.annotate?.(minimum),
      ...annotations
    });
  };
}
function makeIsBetween(deriveOptions) {
  const greaterThanOrEqualTo = isGreaterThanOrEqualTo(deriveOptions.order);
  const greaterThan = isGreaterThan(deriveOptions.order);
  const lessThanOrEqualTo = isLessThanOrEqualTo(deriveOptions.order);
  const lessThan = isLessThan(deriveOptions.order);
  const formatter = deriveOptions.formatter ?? format;
  return (options, annotations) => {
    const gte = options.exclusiveMinimum ? greaterThan : greaterThanOrEqualTo;
    const lte = options.exclusiveMaximum ? lessThan : lessThanOrEqualTo;
    return makeFilter2((input) => gte(input, options.minimum) && lte(input, options.maximum), {
      expected: `a value between ${formatter(options.minimum)}${options.exclusiveMinimum ? " (excluded)" : ""} and ${formatter(options.maximum)}${options.exclusiveMaximum ? " (excluded)" : ""}`,
      arbitrary: {
        constraint: {
          ordered: {
            order: deriveOptions.order,
            minimum: options.minimum,
            maximum: options.maximum,
            ...options.exclusiveMinimum && {
              exclusiveMinimum: true
            },
            ...options.exclusiveMaximum && {
              exclusiveMaximum: true
            }
          }
        }
      },
      ...deriveOptions.annotate?.(options),
      ...annotations
    });
  };
}
function encodeNumberPayload(number) {
  if (!globalThis.Number.isFinite(number)) {
    throw new globalThis.RangeError(`Expected a finite number, got ${format(number)}`);
  }
  return number;
}
var isGreaterThan2 = /* @__PURE__ */ makeIsGreaterThan({
  order: Number2,
  annotate: (exclusiveMinimum) => ({
    representation: {
      id: "effect/schema/isGreaterThan",
      payload: {
        exclusiveMinimum: encodeNumberPayload(exclusiveMinimum)
      }
    },
    toJsonSchema: () => ({
      exclusiveMinimum
    }),
    toCode: () => ({
      runtime: `Schema.isGreaterThan(${format(exclusiveMinimum)})`
    })
  })
});
var isGreaterThanOrEqualTo2 = /* @__PURE__ */ makeIsGreaterThanOrEqualTo({
  order: Number2,
  annotate: (minimum) => ({
    representation: {
      id: "effect/schema/isGreaterThanOrEqualTo",
      payload: {
        minimum: encodeNumberPayload(minimum)
      }
    },
    toJsonSchema: () => ({
      minimum
    }),
    toCode: () => ({
      runtime: `Schema.isGreaterThanOrEqualTo(${format(minimum)})`
    })
  })
});
var isBetween2 = /* @__PURE__ */ makeIsBetween({
  order: Number2,
  annotate: (options) => {
    const exclusiveMinimum = options.exclusiveMinimum ? true : undefined;
    const exclusiveMaximum = options.exclusiveMaximum ? true : undefined;
    const payload = {
      minimum: encodeNumberPayload(options.minimum),
      maximum: encodeNumberPayload(options.maximum),
      ...exclusiveMinimum && {
        exclusiveMinimum
      },
      ...exclusiveMaximum && {
        exclusiveMaximum
      }
    };
    return {
      representation: {
        id: "effect/schema/isBetween",
        payload
      },
      toJsonSchema: () => ({
        [exclusiveMinimum ? "exclusiveMinimum" : "minimum"]: options.minimum,
        [exclusiveMaximum ? "exclusiveMaximum" : "maximum"]: options.maximum
      }),
      toCode: () => ({
        runtime: `Schema.isBetween({ minimum: ${format(options.minimum)}, maximum: ${format(options.maximum)}, exclusiveMinimum: ${format(exclusiveMinimum)}, exclusiveMaximum: ${format(exclusiveMaximum)} })`
      })
    };
  }
});
function isInt(annotations) {
  return makeFilter2((n) => globalThis.Number.isSafeInteger(n), {
    expected: "an integer",
    representation: {
      id: "effect/schema/isInt",
      payload: null
    },
    toJsonSchema: () => ({
      type: "integer"
    }),
    toCode: () => ({
      runtime: "Schema.isInt()"
    }),
    arbitrary: {
      constraint: {
        integer: true
      }
    },
    ...annotations
  });
}
var Int = /* @__PURE__ */ Number5.check(/* @__PURE__ */ isInt());
var Natural = /* @__PURE__ */ Int.check(/* @__PURE__ */ isGreaterThanOrEqualTo2(0));
var getErrorOptionsKey = (options) => (options?.includeStack === true ? 1 : 0) | (options?.excludeCause === true ? 2 : 0);
var getErrorOptions = (key) => {
  switch (key) {
    case 0:
      return;
    case 1:
      return {
        includeStack: true
      };
    case 2:
      return {
        excludeCause: true
      };
    case 3:
      return {
        includeStack: true,
        excludeCause: true
      };
  }
};
var defectSchemaCache = [];
function Defect(options) {
  const key = getErrorOptionsKey(options);
  const cached = defectSchemaCache[key];
  if (cached !== undefined) {
    return cached;
  }
  const schema = Json2.pipe(decodeTo2(Unknown2, defectFromJson(getErrorOptions(key))));
  defectSchemaCache[key] = schema;
  return schema;
}
var RegExp2 = /* @__PURE__ */ instanceOf(globalThis.RegExp, {
  representation: {
    id: "effect/schema/RegExp",
    payload: null
  },
  toCode: () => ({
    runtime: `Schema.RegExp`,
    Type: `globalThis.RegExp`
  }),
  expected: "RegExp",
  toCodecJson: () => link()(Struct({
    source: String4,
    flags: String4
  }), transformOrFail2({
    decode: (e, options) => try_3({
      try: () => new globalThis.RegExp(e.source, e.flags),
      catch: () => new InvalidValue({
        expected: "valid RegExp source and flags"
      }, e, options)
    }),
    encode: (regExp) => succeed5({
      source: regExp.source,
      flags: regExp.flags
    })
  })),
  toArbitrary: () => (fc) => fc.tuple(fc.constantFrom(".", ".*", "\\d+", "\\w+", "[a-z]+", "[A-Z]+", "[0-9]+", "^[a-zA-Z0-9]+$", "^\\d{4}-\\d{2}-\\d{2}$"), fc.uniqueArray(fc.constantFrom("g", "i", "m", "s", "u", "y"), {
    minLength: 0,
    maxLength: 6
  }).map((flags) => flags.join(""))).map(([source, flags]) => new globalThis.RegExp(source, flags)),
  toEquivalence: () => (a, b) => a.source === b.source && a.flags === b.flags
});
var URLString = /* @__PURE__ */ String4.annotate({
  expected: "a string that will be decoded as a URL"
});
var URL2 = /* @__PURE__ */ instanceOf(globalThis.URL, {
  representation: {
    id: "effect/schema/URL",
    payload: null
  },
  toCode: () => ({
    runtime: `Schema.URL`,
    Type: `globalThis.URL`
  }),
  expected: "URL",
  toCodecJson: () => link()(URLString, urlFromString),
  toArbitrary: () => (fc) => fc.webUrl().map((s) => new globalThis.URL(s)),
  toEquivalence: () => (a, b) => a.toString() === b.toString()
});
var JsonString = /* @__PURE__ */ String4.annotate({
  expected: "a string that will be decoded as JSON",
  contentMediaType: "application/json"
});
function fromJsonString2(schema, options) {
  return JsonString.pipe(decodeTo2(schema, fromJsonString(options)));
}
var File = /* @__PURE__ */ instanceOf(globalThis.File, {
  representation: {
    id: "effect/schema/File",
    payload: null
  },
  toCode: () => ({
    runtime: `Schema.File`,
    Type: `globalThis.File`
  }),
  expected: "File",
  toCodecJson: () => link()(Struct({
    data: String4.check(isBase64()),
    type: String4,
    name: String4,
    lastModified: Int
  }), transformOrFail2({
    decode: (e, options) => match2(decodeBase64(e.data), {
      onFailure: () => fail6(new InvalidValue({
        expected: "a valid Base64 string"
      }, e.data, options)),
      onSuccess: (bytes) => {
        const buffer = new globalThis.Uint8Array(bytes);
        return succeed5(new globalThis.File([buffer], e.name, {
          type: e.type,
          lastModified: e.lastModified
        }));
      }
    }),
    encode: (file, options) => tryPromise2({
      try: async () => {
        const bytes = new globalThis.Uint8Array(await file.arrayBuffer());
        return {
          data: encodeBase64(bytes),
          type: file.type,
          name: file.name,
          lastModified: file.lastModified
        };
      },
      catch: () => new InvalidValue({
        expected: "a readable File"
      }, file, options)
    })
  }))
});
var FormData2 = /* @__PURE__ */ instanceOf(globalThis.FormData, {
  representation: {
    id: "effect/schema/FormData",
    payload: null
  },
  toCode: () => ({
    runtime: `Schema.FormData`,
    Type: `globalThis.FormData`
  }),
  expected: "FormData",
  toCodecJson: () => link()(ArraySchema(Tuple2([String4, Union2([Struct({
    _tag: tag("String"),
    value: String4
  }), Struct({
    _tag: tag("File"),
    value: File
  })])])), transformOrFail2({
    decode: (e) => {
      const out = new globalThis.FormData;
      for (const [key, entry] of e) {
        out.append(key, entry.value);
      }
      return succeed5(out);
    },
    encode: (formData) => {
      return succeed5(globalThis.Array.from(formData.entries()).map(([key, value]) => {
        if (typeof value === "string") {
          return [key, {
            _tag: "String",
            value
          }];
        } else {
          return [key, {
            _tag: "File",
            value
          }];
        }
      }));
    }
  }))
});
var URLSearchParams2 = /* @__PURE__ */ instanceOf(globalThis.URLSearchParams, {
  representation: {
    id: "effect/schema/URLSearchParams",
    payload: null
  },
  toCode: () => ({
    runtime: `Schema.URLSearchParams`,
    Type: `globalThis.URLSearchParams`
  }),
  expected: "URLSearchParams",
  toCodecJson: () => link()(String4.annotate({
    expected: "a query string that will be decoded as URLSearchParams"
  }), transform2({
    decode: (e) => new globalThis.URLSearchParams(e),
    encode: (params) => params.toString()
  }))
});
var Base64String = /* @__PURE__ */ String4.annotate({
  expected: "a base64 encoded string that will be decoded as Uint8Array",
  format: "byte",
  contentEncoding: "base64"
});
var Uint8Array2 = /* @__PURE__ */ instanceOf(globalThis.Uint8Array, {
  representation: {
    id: "effect/schema/Uint8Array",
    payload: null
  },
  toCode: () => ({
    runtime: `Schema.Uint8Array`,
    Type: `globalThis.Uint8Array`
  }),
  expected: "Uint8Array",
  toCodecJson: () => link()(Base64String, uint8ArrayFromBase64String),
  toArbitrary: () => (fc) => fc.uint8Array()
});
var immerable = /* @__PURE__ */ globalThis.Symbol.for("immer-draftable");
var payloadToken = {};
function makeClass(Inherited, identifier, struct2, annotations, proto) {
  const getClassSchema = getClassSchemaFactory(struct2, identifier, annotations);
  const ClassTypeId = getClassTypeId(identifier);
  const out = class extends Inherited {
    constructor(...[input, options]) {
      const internalOptions = options;
      const payload = internalOptions?.["~payload"];
      const value = payload?.token === payloadToken ? payload.value : struct2.make(input ?? {}, options);
      super(value, {
        ...options,
        disableChecks: true,
        "~payload": {
          token: payloadToken,
          value
        }
      });
    }
    static [TypeId17] = TypeId17;
    get [ClassTypeId]() {
      return ClassTypeId;
    }
    static [immerable] = true;
    static identifier = identifier;
    static fields = struct2.fields;
    static get ast() {
      return getClassSchema(this).ast;
    }
    static pipe() {
      return pipeArguments(this, arguments);
    }
    static rebuild(ast) {
      return getClassSchema(this).rebuild(ast);
    }
    static make(input, options) {
      return new this(input, options);
    }
    static makeOption(input, options) {
      return makeOption(getClassSchema(this))(input ?? {}, options);
    }
    static makeEffect(input, options) {
      return getClassSchema(this).makeEffect(input ?? {}, options);
    }
    static annotate(annotations) {
      return this.rebuild(annotate(this.ast, annotations));
    }
    static annotateKey(annotations) {
      return this.rebuild(annotateKey(this.ast, annotations));
    }
    static check(...checks) {
      return this.rebuild(appendChecks(this.ast, checks));
    }
    static extend(identifier2) {
      return (schema, annotations) => {
        const extension = isStruct(schema) ? schema : Struct(schema);
        const fields = {
          ...struct2.fields,
          ...extension.fields
        };
        const ast = struct(fields, struct2.ast.checks, {
          identifier: identifier2
        });
        return makeClass(this, identifier2, makeStruct(appendChecks(ast, extension.ast.checks), fields), annotations, proto);
      };
    }
    static mapFields(f, options) {
      return struct2.mapFields(f, options);
    }
  };
  if (proto !== undefined) {
    Object.assign(out.prototype, proto(identifier));
  }
  return out;
}
function getClassTransformation(self) {
  return new Transformation(transform((input) => new self(input, {
    "~payload": {
      token: payloadToken,
      value: input
    }
  })), passthrough2());
}
function getClassTypeId(identifier) {
  return `~effect/Schema/Class/${identifier}`;
}
function getClassSchemaFactory(from, identifier, annotations) {
  let memo;
  return (self) => {
    if (memo !== undefined) {
      return memo;
    }
    const ClassTypeId = getClassTypeId(identifier);
    const isClassValue = (input) => input instanceof self || hasProperty(input, ClassTypeId);
    const transformation = getClassTransformation(self);
    const to = make15(new Declaration([from.ast], () => (input, ast, options) => {
      return isClassValue(input) ? succeed5(input) : fail6(new InvalidType(ast, input, options));
    }, {
      identifier,
      [CONSTRUCTOR_ANNOTATION_KEY]: ([from]) => ({
        isConstructed: isClassValue,
        link: new Link(from, transformation)
      }),
      toCodec: ([from]) => new Link(from.ast, transformation),
      toArbitrary: ([from]) => () => ({
        arbitrary: from.arbitrary.map((args) => new self(args)),
        terminal: from.terminal?.map((args) => new self(args))
      }),
      toFormatter: ([from]) => (t) => `${self.identifier}(${from(t)})`,
      [SENTINELS_ANNOTATION_KEY]: collectSentinels(from.ast),
      ...annotations
    }));
    return memo = decodeTo2(to, transformation)(from);
  };
}
function isStruct(schema) {
  return isSchema(schema);
}
var Class4 = (identifier) => (schema, annotations) => {
  const struct = isStruct(schema) ? schema : Struct(schema);
  return makeClass(Class3, identifier, struct, annotations, (identifier) => ({
    toString() {
      return `${identifier}(${format({
        ...this
      })})`;
    }
  }));
};
var Error3 = (identifier) => (schema, annotations) => {
  const struct = isStruct(schema) ? schema : Struct(schema);
  const self = makeClass(Error2, identifier, struct, annotations, (identifier) => ({
    name: identifier
  }));
  return self;
};
var TaggedError3 = (identifier) => {
  return (tagValue, schema, annotations) => {
    const struct = isStruct(schema) ? schema.mapFields((fields) => ({
      _tag: tag(tagValue),
      ...fields
    }), {
      unsafePreserveChecks: true
    }) : TaggedStruct(tagValue, schema);
    return Error3(identifier ?? tagValue)(struct, annotations);
  };
};
var Json2 = /* @__PURE__ */ make15(/* @__PURE__ */ annotate(Json, {
  toCode: () => ({
    runtime: "Schema.Json",
    Type: "Schema.Json"
  })
}));
// core/packages/util/src/flock.ts
var Flock;
((Flock2) => {
  let global;
  function setGlobal(g) {
    global = g;
  }
  Flock2.setGlobal = setGlobal;
  const root = () => {
    if (!global)
      throw new Error("Flock global not set");
    return path.join(global.state, "locks");
  };
  const defaultOpts = {
    staleMs: 60000,
    timeoutMs: 5 * 60000,
    baseDelayMs: 100,
    maxDelayMs: 2000
  };
  function code(err) {
    if (typeof err !== "object" || err === null || !("code" in err))
      return;
    const value = err.code;
    if (typeof value !== "string")
      return;
    return value;
  }
  function sleep(ms, signal) {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) {
        reject(signal.reason ?? new Error("Aborted"));
        return;
      }
      let timer;
      const done = () => {
        signal?.removeEventListener("abort", abort);
        resolve();
      };
      const abort = () => {
        if (timer) {
          clearTimeout(timer);
        }
        signal?.removeEventListener("abort", abort);
        reject(signal?.reason ?? new Error("Aborted"));
      };
      signal?.addEventListener("abort", abort, { once: true });
      timer = setTimeout(done, ms);
    });
  }
  function jitter(ms) {
    const j = Math.floor(ms * 0.3);
    const d = Math.floor(Math.random() * (2 * j + 1)) - j;
    return Math.max(0, ms + d);
  }
  function mono() {
    return performance.now();
  }
  function wall() {
    return performance.timeOrigin + mono();
  }
  async function stats(file) {
    try {
      return await stat(file);
    } catch (err) {
      const errCode = code(err);
      if (errCode === "ENOENT" || errCode === "ENOTDIR")
        return;
      throw err;
    }
  }
  async function stale(lockDir, heartbeatPath, metaPath, staleMs) {
    const now = wall();
    const heartbeat = await stats(heartbeatPath);
    if (heartbeat) {
      return now - heartbeat.mtimeMs > staleMs;
    }
    const meta = await stats(metaPath);
    if (meta) {
      return now - meta.mtimeMs > staleMs;
    }
    const dir = await stats(lockDir);
    if (!dir) {
      return false;
    }
    return now - dir.mtimeMs > staleMs;
  }
  async function tryAcquireLockDir(lockDir, opts) {
    const token = randomUUID?.() ?? randomBytes(16).toString("hex");
    const metaPath = path.join(lockDir, "meta.json");
    const heartbeatPath = path.join(lockDir, "heartbeat");
    try {
      await mkdir(lockDir, { mode: 448 });
    } catch (err) {
      if (code(err) !== "EEXIST") {
        throw err;
      }
      if (!await stale(lockDir, heartbeatPath, metaPath, opts.staleMs)) {
        return { acquired: false };
      }
      const breakerPath = lockDir + ".breaker";
      try {
        await mkdir(breakerPath, { mode: 448 });
      } catch (claimErr) {
        const errCode = code(claimErr);
        if (errCode === "EEXIST") {
          const breaker = await stats(breakerPath);
          if (breaker && wall() - breaker.mtimeMs > opts.staleMs) {
            await rm(breakerPath, { recursive: true, force: true }).catch(() => {
              return;
            });
          }
          return { acquired: false };
        }
        if (errCode === "ENOENT" || errCode === "ENOTDIR") {
          return { acquired: false };
        }
        throw claimErr;
      }
      try {
        if (!await stale(lockDir, heartbeatPath, metaPath, opts.staleMs)) {
          return { acquired: false };
        }
        await rm(lockDir, { recursive: true, force: true });
        try {
          await mkdir(lockDir, { mode: 448 });
        } catch (retryErr) {
          const errCode = code(retryErr);
          if (errCode === "EEXIST" || errCode === "ENOTEMPTY") {
            return { acquired: false };
          }
          throw retryErr;
        }
      } finally {
        await rm(breakerPath, { recursive: true, force: true }).catch(() => {
          return;
        });
      }
    }
    const meta = {
      token,
      pid: process.pid,
      hostname: os.hostname(),
      createdAt: new Date().toISOString()
    };
    await writeFile(heartbeatPath, "", { flag: "wx" }).catch(async () => {
      await rm(lockDir, { recursive: true, force: true });
      throw new Error("Lock acquired but heartbeat already existed (possible compromise).");
    });
    await writeFile(metaPath, JSON.stringify(meta, null, 2), { flag: "wx" }).catch(async () => {
      await rm(lockDir, { recursive: true, force: true });
      throw new Error("Lock acquired but meta.json already existed (possible compromise).");
    });
    let timer;
    const startHeartbeat = (intervalMs = Math.max(100, Math.floor(opts.staleMs / 3))) => {
      if (timer)
        return;
      timer = setInterval(() => {
        const t = new Date;
        utimes(heartbeatPath, t, t).catch(() => {
          return;
        });
      }, intervalMs);
      timer.unref?.();
    };
    const release = async () => {
      if (timer) {
        clearInterval(timer);
        timer = undefined;
      }
      const current = await readFile(metaPath, "utf8").then((raw) => {
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== "object")
          return {};
        return {
          token: "token" in parsed && typeof parsed.token === "string" ? parsed.token : undefined
        };
      }).catch((err) => {
        const errCode = code(err);
        if (errCode === "ENOENT" || errCode === "ENOTDIR") {
          throw new Error("Refusing to release: lock is compromised (metadata missing).");
        }
        if (err instanceof SyntaxError) {
          throw new Error("Refusing to release: lock is compromised (metadata invalid).");
        }
        throw err;
      });
      if (current.token !== token) {
        throw new Error("Refusing to release: lock token mismatch (not the owner).");
      }
      await rm(lockDir, { recursive: true, force: true });
    };
    return {
      acquired: true,
      startHeartbeat,
      release
    };
  }
  async function acquireLockDir(lockDir, input, opts) {
    const stop = mono() + opts.timeoutMs;
    let attempt = 0;
    let waited = 0;
    let delay = opts.baseDelayMs;
    while (true) {
      input.signal?.throwIfAborted();
      const res = await tryAcquireLockDir(lockDir, opts);
      if (res.acquired) {
        return res;
      }
      if (mono() > stop) {
        throw new Error(`Timed out waiting for lock: ${input.key}`);
      }
      attempt += 1;
      const ms = jitter(delay);
      await input.onWait?.({
        key: input.key,
        attempt,
        delay: ms,
        waited
      });
      await sleep(ms, input.signal);
      waited += ms;
      delay = Math.min(opts.maxDelayMs, Math.floor(delay * 1.7));
    }
  }
  async function acquire(key, input = {}) {
    input.signal?.throwIfAborted();
    const cfg = {
      staleMs: input.staleMs ?? defaultOpts.staleMs,
      timeoutMs: input.timeoutMs ?? defaultOpts.timeoutMs,
      baseDelayMs: input.baseDelayMs ?? defaultOpts.baseDelayMs,
      maxDelayMs: input.maxDelayMs ?? defaultOpts.maxDelayMs
    };
    const dir = input.dir ?? root();
    await mkdir(dir, { recursive: true });
    const lockfile = path.join(dir, Hash.fast(key) + ".lock");
    const lock = await acquireLockDir(lockfile, {
      key,
      onWait: input.onWait,
      signal: input.signal
    }, cfg);
    lock.startHeartbeat();
    const release = () => lock.release();
    return {
      release,
      [Symbol.asyncDispose]() {
        return release();
      }
    };
  }
  Flock2.acquire = acquire;
  async function withLock(key, fn, input = {}) {
    await using _ = await acquire(key, input);
    input.signal?.throwIfAborted();
    return await fn();
  }
  Flock2.withLock = withLock;
  Flock2.effect = fn2("Flock.effect")(function* (key, input = {}) {
    return yield* acquireRelease2(promise2((signal) => Flock.acquire(key, { ...input, signal })).pipe(withSpan2("Flock.acquire", {
      attributes: { key }
    })), (lock) => promise2(() => lock.release()).pipe(withSpan2("Flock.release"))).pipe(asVoid2);
  });
})(Flock ||= {});

// core/packages/core/src/session/acp/projection.ts
import { createHash as createHash2 } from "crypto";
// core/packages/schema/src/tool.ts
var CallID = String4.pipe(brand2("Tool.CallID"));

class Error4 extends TaggedError3()("Tool.Error", {
  message: String4,
  error: optional2(Defect()),
  metadata: optional2(Record(String4, Unknown2))
}) {
}
var TextContent = Struct({
  type: Literal2("text"),
  text: String4
}).annotate({ identifier: "Tool.TextContent" });
var FileContent = Struct({
  type: Literal2("file"),
  uri: String4,
  mime: String4,
  name: optional2(String4)
}).annotate({ identifier: "Tool.FileContent" });
var Content = Union2([TextContent, FileContent]).pipe(toTaggedUnion("type")).annotate({ identifier: "Tool.Content" });

// core/packages/ai/src/schema/ids.ts
var ProtocolID = String4;
var RouteID = String4;
var ModelID = String4.pipe(brand2("AI.ModelID"));
var ProviderID = String4.pipe(brand2("AI.ProviderID"));
var ResponseID = String4;
var ContentBlockID = String4;
var ToolCallID = String4;

// core/packages/ai/src/schema/errors.ts
var ProviderFailureClassification = Literals(["context-overflow", "payload-too-large"]);

class HttpContext extends Class4("AI.HttpContext")({
  url: String4,
  status: Int.check(isBetween2({ minimum: 100, maximum: 599 })),
  headers: Record(String4, String4)
}) {
}

class HttpRateLimitDetails extends Class4("AI.HttpRateLimitDetails")({
  retryAfterMs: optional2(Number5),
  limit: optional2(Record(String4, String4)),
  remaining: optional2(Record(String4, String4)),
  reset: optional2(Record(String4, String4))
}) {
}
var ReasonFields = {
  message: String4,
  body: optional2(String4),
  http: optional2(HttpContext),
  cause: optional2(Defect({ includeStack: true }))
};

class InvalidRequestError extends TaggedError3("AI.Error.InvalidRequest")("InvalidRequest", {
  ...ReasonFields,
  parameter: optional2(String4),
  classification: optional2(ProviderFailureClassification)
}) {
}

class UnsupportedOperationError extends TaggedError3("AI.Error.UnsupportedOperation")("UnsupportedOperation", {
  ...ReasonFields,
  operation: String4,
  provider: optional2(ProviderID),
  route: optional2(RouteID)
}) {
}

class ProviderConfigurationError extends TaggedError3("AI.Error.ProviderConfiguration")("ProviderConfiguration", {
  provider: ProviderID,
  message: String4
}) {
}

class NoRouteError extends TaggedError3("AI.Error.NoRoute")("NoRoute", {
  ...ReasonFields,
  route: RouteID,
  provider: ProviderID,
  model: ModelID
}) {
}

class AuthenticationError extends TaggedError3("AI.Error.Authentication")("Authentication", ReasonFields) {
}

class RateLimitError extends TaggedError3("AI.Error.RateLimit")("RateLimit", {
  ...ReasonFields,
  retryAfterMs: optional2(Number5),
  rateLimit: optional2(HttpRateLimitDetails)
}) {
}

class QuotaExceededError extends TaggedError3("AI.Error.QuotaExceeded")("QuotaExceeded", ReasonFields) {
}

class ContentPolicyError extends TaggedError3("AI.Error.ContentPolicy")("ContentPolicy", ReasonFields) {
}

class ProviderInternalError extends TaggedError3("AI.Error.ProviderInternal")("ProviderInternal", {
  ...ReasonFields,
  retryAfterMs: optional2(Number5)
}) {
}
var TransportType = Literals(["http", "websocket"]);
var TransportOperation = Literals(["request", "read", "write"]);

class TransportError extends TaggedError3("AI.Error.Transport")("Transport", {
  ...ReasonFields,
  transport: TransportType,
  operation: TransportOperation,
  code: optional2(String4),
  url: optional2(String4),
  phase: optional2(Literals(["prepare", "queue", "connect", "send", "receive", "decode", "complete", "fallback", "close"])),
  delivery: optional2(Literals(["not-sent", "rejected", "ambiguous", "accepted"])),
  recovery: optional2(Literals(["retry-connect", "retry-full", "rotate-and-retry-full", "fallback-http", "fail"]))
}) {
}

class InvalidProviderOutputError extends TaggedError3("AI.Error.InvalidProviderOutput")("InvalidProviderOutput", {
  ...ReasonFields,
  classification: optional2(Literals(["incomplete-stream"])),
  route: optional2(String4)
}) {
}

class UnknownProviderError extends TaggedError3("AI.Error.UnknownProvider")("UnknownProvider", ReasonFields) {
}

class TimeoutError2 extends TaggedError3("AI.Error.Timeout")("Timeout", {
  ...ReasonFields,
  timeoutMs: optional2(Number5)
}) {
}
var AIErrorReason = Union2([
  InvalidRequestError,
  UnsupportedOperationError,
  NoRouteError,
  AuthenticationError,
  RateLimitError,
  QuotaExceededError,
  ContentPolicyError,
  ProviderInternalError,
  TransportError,
  InvalidProviderOutputError,
  UnknownProviderError,
  TimeoutError2
]).pipe(toTaggedUnion("_tag"));

class AIError extends TaggedError3()("AI.Error", {
  reason: AIErrorReason
}) {
  cause = this.reason;
  get message() {
    return this.reason.message;
  }
}

class ToolFailure extends Error4 {
}

// core/packages/ai/src/generation.ts
var Status = Literals(["queued", "running", "completed", "failed", "cancelled", "expired"]);
var DEFAULT_POLL_INTERVAL = seconds(5);
var DEFAULT_POLL_TIMEOUT = minutes(10);
var QueuedEvent = Struct({
  type: tag("generation-queued"),
  id: String4,
  position: optional2(Number5)
}).annotate({ identifier: "Generation.Event.Queued" });
var ProgressEvent = Struct({
  type: tag("generation-progress"),
  id: String4,
  progress: optional2(Number5)
}).annotate({ identifier: "Generation.Event.Progress" });
var TERMINAL = new Set(["completed", "failed", "cancelled", "expired"]);
var isTerminal = (status) => TERMINAL.has(status);

class Generation {
  route;
  token;
  id;
  status;
  progress;
  position;
  constructor(route, token, snapshot) {
    this.route = route;
    this.token = token;
    this.id = snapshot.id;
    this.status = snapshot.status;
    this.progress = snapshot.progress;
    this.position = snapshot.position;
  }
  get snapshot() {
    return {
      id: this.id,
      status: this.status,
      progress: this.progress,
      position: this.position
    };
  }
  get terminal() {
    return isTerminal(this.status);
  }
  refresh() {
    return this.route.status.pipe(map7((snapshot) => new Generation(this.route, this.token, snapshot)));
  }
  result() {
    return this.route.result;
  }
  await(options) {
    const timeout = fromInputUnsafe(options?.poll?.timeout ?? DEFAULT_POLL_TIMEOUT);
    const settled = this.terminal ? succeed5(this) : this.poll(options?.poll);
    return settled.pipe(flatMap2((generation) => generation.result()), timeoutOrElse2({ duration: timeout, orElse: () => timeoutError(this.id, timeout) }));
  }
  cancel() {
    return this.route.cancel ?? void_3;
  }
  events(options) {
    if (this.terminal)
      return make10(this.event());
    const timeout = fromInputUnsafe(options?.poll?.timeout ?? DEFAULT_POLL_TIMEOUT);
    return unwrap2(currentTimeMillis2.pipe(map7((start) => {
      const deadline = start + toMillis(timeout);
      const refresh = within(this.refresh(), this.id, timeout, deadline);
      const schedule = this.schedule(options?.poll).pipe(modifyDelay((meta) => succeed5(min2(meta.duration, millis(Math.max(0, deadline - meta.now))))));
      return fromEffectSchedule(refresh, schedule).pipe(takeUntil((generation) => generation.terminal), map9((generation) => generation.event()));
    })));
  }
  event() {
    if (this.terminal)
      return { type: "generation-finished", id: this.id, status: this.status };
    if (this.status === "queued")
      return { type: "generation-queued", id: this.id, position: this.position };
    return { type: "generation-progress", id: this.id, progress: this.progress };
  }
  poll(poll) {
    return this.refresh().pipe(repeat2({ schedule: this.schedule(poll), until: (generation) => generation.terminal }));
  }
  schedule(poll) {
    return spaced(poll?.interval ?? DEFAULT_POLL_INTERVAL);
  }
}
var resultEvents = (generation, expand, options) => {
  const timeout = fromInputUnsafe(options?.poll?.timeout ?? DEFAULT_POLL_TIMEOUT);
  return unwrap2(currentTimeMillis2.pipe(map7((start) => generation.events(options).pipe(filter6((event) => event.type !== "generation-finished"), concat(fromIterableEffect(within(generation.result(), generation.id, timeout, start + toMillis(timeout)).pipe(map7(expand))))))));
};
var within = (effect, id, timeout, deadline) => currentTimeMillis2.pipe(flatMap2((now) => now >= deadline ? fail6(timeoutError(id, timeout)) : effect.pipe(timeoutOrElse2({
  duration: millis(deadline - now),
  orElse: () => fail6(timeoutError(id, timeout))
}))));
var timeoutError = (id, timeout) => new AIError({
  reason: new TimeoutError2({
    message: `Generation ${id} did not finish within ${format2(timeout)}`,
    timeoutMs: toMillis(timeout)
  })
});
// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/Headers.js
var TypeId18 = /* @__PURE__ */ Symbol.for("~effect/http/Headers");
var Proto3 = /* @__PURE__ */ Object.defineProperties(/* @__PURE__ */ Object.create(null), {
  [TypeId18]: {
    value: TypeId18
  },
  [symbolRedactable]: {
    value(context) {
      return redact2(this, get(context, CurrentRedactedNames));
    }
  },
  toJSON: {
    value() {
      return redact(this);
    }
  },
  [symbol2]: {
    value(that) {
      return Equivalence3(this, that);
    }
  },
  [symbol]: {
    value() {
      return structure(this);
    }
  },
  toString: {
    value: BaseProto.toString
  },
  [NodeInspectSymbol]: {
    value: BaseProto[NodeInspectSymbol]
  }
});
var make16 = (input) => Object.assign(Object.create(Proto3), input);
var Equivalence3 = /* @__PURE__ */ makeEquivalence2(/* @__PURE__ */ strictEqual());
var empty6 = /* @__PURE__ */ Object.create(Proto3);
var fromInput = (input) => {
  if (input === undefined) {
    return empty6;
  } else if (Symbol.iterator in input) {
    const out = Object.create(Proto3);
    for (const [k, v] of input) {
      out[k.toLowerCase()] = v;
    }
    return out;
  }
  const out = Object.create(Proto3);
  for (const [k, v] of Object.entries(input)) {
    if (Array.isArray(v)) {
      out[k.toLowerCase()] = v.join(", ");
    } else if (v !== undefined) {
      out[k.toLowerCase()] = v;
    }
  }
  return out;
};
var fromRecordUnsafe = (input) => Object.setPrototypeOf(input, Proto3);
var set = /* @__PURE__ */ dual(3, (self, key, value) => {
  const out = make16(self);
  out[key.toLowerCase()] = value;
  return out;
});
var setAll = /* @__PURE__ */ dual(2, (self, headers) => make16({
  ...self,
  ...fromInput(headers)
}));
var merge3 = /* @__PURE__ */ dual(2, (self, headers) => {
  const out = make16(self);
  Object.assign(out, headers);
  return out;
});
var remove = /* @__PURE__ */ dual(2, (self, key) => {
  const out = make16(self);
  delete out[key.toLowerCase()];
  return out;
});
var redact2 = /* @__PURE__ */ dual(2, (self, key) => {
  const out = {
    ...self
  };
  const modify = (key) => {
    if (typeof key === "string") {
      const k = key.toLowerCase();
      if (k in self) {
        out[k] = make14(self[k]);
      }
    } else {
      for (const name in self) {
        if (key.test(name)) {
          out[name] = make14(self[name]);
        }
      }
    }
  };
  if (Array.isArray(key)) {
    for (let i = 0;i < key.length; i++) {
      modify(key[i]);
    }
  } else {
    modify(key);
  }
  return out;
});
var isRedactedName = (name, patterns) => {
  for (let i = 0;i < patterns.length; i++) {
    const pattern = patterns[i];
    if (typeof pattern === "string") {
      if (pattern.toLowerCase() === name) {
        return true;
      }
    } else if (pattern.test(name)) {
      return true;
    }
  }
  return false;
};
var CurrentRedactedNames = /* @__PURE__ */ Reference("effect/Headers/CurrentRedactedNames", {
  defaultValue: () => ["authorization", "cookie", "set-cookie", "x-api-key"]
});

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/Cookies.js
var TypeId19 = "~effect/http/Cookies";
var CookieTypeId = "~effect/http/Cookies/Cookie";
var Proto4 = {
  [TypeId19]: TypeId19,
  ...BaseProto,
  toJSON() {
    return {
      _id: "effect/Cookies",
      cookies: map2(this.cookies, (cookie) => cookie.toJSON())
    };
  },
  pipe() {
    return pipeArguments(this, arguments);
  }
};
var fromReadonlyRecord = (cookies) => {
  const self = Object.create(Proto4);
  self.cookies = cookies;
  return self;
};
var fromIterable3 = (cookies) => {
  const record = {};
  for (const cookie of cookies) {
    assignProperty(record, cookie.name, cookie);
  }
  return fromReadonlyRecord(record);
};
var fromSetCookie = (headers) => {
  const arrayHeaders = typeof headers === "string" ? [headers] : headers;
  const cookies = [];
  for (const header of arrayHeaders) {
    const cookie = parseSetCookie(header.trim());
    if (cookie) {
      cookies.push(cookie);
    }
  }
  return fromIterable3(cookies);
};
function parseSetCookie(header) {
  const parts = header.split(";").map((_) => _.trim()).filter((_) => _ !== "");
  if (parts.length === 0) {
    return;
  }
  const firstEqual = parts[0].indexOf("=");
  if (firstEqual === -1) {
    return;
  }
  const name = parts[0].slice(0, firstEqual);
  if (!fieldContentRegExp.test(name)) {
    return;
  }
  const valueEncoded = parts[0].slice(firstEqual + 1);
  const value = tryDecodeURIComponent(valueEncoded);
  if (parts.length === 1) {
    return Object.assign(Object.create(CookieProto), {
      name,
      value,
      valueEncoded
    });
  }
  const options = {};
  for (let i = 1;i < parts.length; i++) {
    const part = parts[i];
    const equalIndex = part.indexOf("=");
    const key = equalIndex === -1 ? part : part.slice(0, equalIndex).trim();
    const value = equalIndex === -1 ? undefined : part.slice(equalIndex + 1).trim();
    switch (key.toLowerCase()) {
      case "domain": {
        if (value === undefined) {
          break;
        }
        const domain = value.trim().replace(/^\./, "");
        if (domain) {
          options.domain = domain;
        }
        break;
      }
      case "expires": {
        if (value === undefined) {
          break;
        }
        const date = new Date(value);
        if (!isNaN(date.getTime())) {
          options.expires = date;
        }
        break;
      }
      case "max-age": {
        if (value === undefined) {
          break;
        }
        const maxAge = parseInt(value, 10);
        if (!isNaN(maxAge)) {
          options.maxAge = seconds(maxAge);
        }
        break;
      }
      case "path": {
        if (value === undefined) {
          break;
        }
        if (value[0] === "/") {
          options.path = value;
        }
        break;
      }
      case "priority": {
        if (value === undefined) {
          break;
        }
        switch (value.toLowerCase()) {
          case "low":
            options.priority = "low";
            break;
          case "medium":
            options.priority = "medium";
            break;
          case "high":
            options.priority = "high";
            break;
        }
        break;
      }
      case "httponly": {
        options.httpOnly = true;
        break;
      }
      case "secure": {
        options.secure = true;
        break;
      }
      case "partitioned": {
        options.partitioned = true;
        break;
      }
      case "samesite": {
        if (value === undefined) {
          break;
        }
        switch (value.toLowerCase()) {
          case "lax":
            options.sameSite = "lax";
            break;
          case "strict":
            options.sameSite = "strict";
            break;
          case "none":
            options.sameSite = "none";
            break;
        }
        break;
      }
    }
  }
  return Object.assign(Object.create(CookieProto), {
    name,
    value,
    valueEncoded,
    options: Object.keys(options).length > 0 ? options : undefined
  });
}
var fieldContentRegExp = /^[\u0009\u0020-\u007e\u0080-\u00ff]+$/;
var CookieProto = {
  [CookieTypeId]: CookieTypeId,
  ...BaseProto,
  toJSON() {
    return {
      _id: "effect/Cookies/Cookie",
      name: this.name,
      value: this.value,
      options: this.options
    };
  }
};
var tryDecodeURIComponent = (str) => {
  try {
    return decodeURIComponent(str);
  } catch (_) {
    return str;
  }
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/UrlParams.js
var TypeId20 = "~effect/http/UrlParams";
var isUrlParams = (u) => hasProperty(u, TypeId20);
var Proto5 = {
  ...PipeInspectableProto,
  [TypeId20]: TypeId20,
  [Symbol.iterator]() {
    return this.params[Symbol.iterator]();
  },
  toJSON() {
    return {
      _id: "UrlParams",
      params: Object.fromEntries(this.params)
    };
  },
  [symbol2](that) {
    return Equivalence4(this, that);
  },
  [symbol]() {
    return array(this.params.flat());
  }
};
var make17 = (params) => {
  const self = Object.create(Proto5);
  self.params = params;
  return self;
};
var fromInput2 = (input) => {
  if (isUrlParams(input)) {
    return input;
  }
  const parsed = fromInputNested(input);
  const out = [];
  for (let i = 0;i < parsed.length; i++) {
    if (Array.isArray(parsed[i][0])) {
      const [keys, value] = parsed[i];
      out.push([`${keys[0]}[${keys.slice(1).join("][")}]`, value]);
    } else {
      out.push(parsed[i]);
    }
  }
  return make17(out);
};
var fromInputNested = (input) => {
  const entries = typeof input[Symbol.iterator] === "function" ? fromIterable(input) : Object.entries(input);
  const out = [];
  for (const [key, value] of entries) {
    if (Array.isArray(value)) {
      for (let i = 0;i < value.length; i++) {
        if (value[i] !== undefined) {
          out.push([key, String(value[i])]);
        }
      }
    } else if (typeof value === "object") {
      const nested = fromInputNested(value);
      for (const [k, v] of nested) {
        out.push([[key, ...typeof k === "string" ? [k] : k], v]);
      }
    } else if (value !== undefined) {
      out.push([key, String(value)]);
    }
  }
  return out;
};
var Equivalence4 = /* @__PURE__ */ make((a, b) => arrayEquivalence(a.params, b.params));
var arrayEquivalence = /* @__PURE__ */ makeEquivalence3(/* @__PURE__ */ makeEquivalence([/* @__PURE__ */ strictEqual(), /* @__PURE__ */ strictEqual()]));
var empty7 = /* @__PURE__ */ make17([]);
var setAll2 = /* @__PURE__ */ dual(2, (self, input) => {
  const out = fromInput2(input);
  const params = out.params;
  const keys = new Set;
  for (let i = 0;i < params.length; i++) {
    keys.add(params[i][0]);
  }
  for (let i = 0;i < self.params.length; i++) {
    if (keys.has(self.params[i][0]))
      continue;
    params.push(self.params[i]);
  }
  return out;
});

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/HttpBody.js
var TypeId21 = "~effect/http/HttpBody";
class Proto6 {
  [TypeId21];
  constructor() {
    this[TypeId21] = TypeId21;
  }
  [NodeInspectSymbol]() {
    return this.toJSON();
  }
  toString() {
    return format(this, {
      ignoreToString: true
    });
  }
}

class Empty2 extends Proto6 {
  _tag = "Empty";
  toJSON() {
    return {
      _id: "effect/HttpBody",
      _tag: "Empty"
    };
  }
}
var empty8 = /* @__PURE__ */ new Empty2;
class Uint8Array3 extends Proto6 {
  _tag = "Uint8Array";
  body;
  contentType;
  contentLength;
  constructor(body, contentType, contentLength) {
    super();
    this.body = body;
    this.contentType = contentType;
    this.contentLength = contentLength;
  }
  toJSON() {
    const toString = this.contentType.startsWith("text/") || this.contentType.endsWith("json");
    return {
      _id: "effect/HttpBody",
      _tag: "Uint8Array",
      body: toString ? new TextDecoder().decode(this.body) : `Uint8Array(${this.body.length})`,
      contentType: this.contentType,
      contentLength: this.contentLength
    };
  }
}
var uint8Array = (body, contentType) => new Uint8Array3(body, contentType ?? "application/octet-stream", body.length);
var encoder2 = /* @__PURE__ */ new TextEncoder;
var text = (body, contentType) => uint8Array(encoder2.encode(body), contentType ?? "text/plain");
class FormData3 extends Proto6 {
  _tag = "FormData";
  contentType = undefined;
  contentLength = undefined;
  formData;
  constructor(formData) {
    super();
    this.formData = formData;
  }
  toJSON() {
    return {
      _id: "effect/HttpBody",
      _tag: "FormData",
      formData: this.formData
    };
  }
}
var formData = (body) => new FormData3(body);

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/HttpClientError.js
var TypeId22 = "~effect/http/HttpClientError";
var isHttpClientError = (u) => hasProperty(u, TypeId22);

class HttpClientError extends (/* @__PURE__ */ TaggedError2("HttpClientError")) {
  constructor(props) {
    if ("cause" in props.reason) {
      super({
        ...props,
        cause: props.reason.cause
      });
    } else {
      super(props);
    }
  }
  [TypeId22] = TypeId22;
  get request() {
    return this.reason.request;
  }
  get response() {
    return "response" in this.reason ? this.reason.response : undefined;
  }
  get message() {
    return this.reason.message;
  }
}
var formatReason = (tag) => tag.endsWith("Error") ? tag.slice(0, -5) : tag;
var formatMessage = (reason, description, info) => description ? `${reason}: ${description} (${info})` : `${reason} error (${info})`;

class TransportError2 extends (/* @__PURE__ */ TaggedError2("TransportError")) {
  get methodAndUrl() {
    return `${this.request.method} ${this.request.url}`;
  }
  get message() {
    return formatMessage(formatReason(this._tag), this.description, this.methodAndUrl);
  }
}
class InvalidUrlError extends (/* @__PURE__ */ TaggedError2("InvalidUrlError")) {
  get methodAndUrl() {
    return `${this.request.method} ${this.request.url}`;
  }
  get message() {
    return formatMessage(formatReason(this._tag), this.description, this.methodAndUrl);
  }
}
class DecodeError extends (/* @__PURE__ */ TaggedError2("DecodeError")) {
  get methodAndUrl() {
    return `${this.request.method} ${this.request.url}`;
  }
  get message() {
    const info = `${this.response.status} ${this.methodAndUrl}`;
    return formatMessage(formatReason(this._tag), this.description, info);
  }
}

class EmptyBodyError extends (/* @__PURE__ */ TaggedError2("EmptyBodyError")) {
  get methodAndUrl() {
    return `${this.request.method} ${this.request.url}`;
  }
  get message() {
    const info = `${this.response.status} ${this.methodAndUrl}`;
    return formatMessage(formatReason(this._tag), this.description, info);
  }
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/HttpMethod.js
var allShort = [["GET", "get"], ["POST", "post"], ["PUT", "put"], ["DELETE", "del"], ["PATCH", "patch"], ["HEAD", "head"], ["OPTIONS", "options"], ["TRACE", "trace"]];

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/internal/httpBody.js
var updateHeaders = (headers, body) => {
  if (body._tag === "Empty" || body._tag === "FormData") {
    return remove(remove(headers, "content-type"), "content-length");
  }
  headers = body.contentType === undefined ? remove(headers, "content-type") : set(headers, "content-type", body.contentType);
  return body.contentLength === undefined ? remove(headers, "content-length") : set(headers, "content-length", body.contentLength.toString());
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/Url.js
class UrlError extends (/* @__PURE__ */ TaggedError2("UrlError")) {
}
var make18 = (url, params, hash) => try_({
  try: () => {
    const urlInstance = new URL(url, baseUrl());
    for (let i = 0;i < params.params.length; i++) {
      const [key, value] = params.params[i];
      if (value !== undefined) {
        urlInstance.searchParams.append(key, value);
      }
    }
    if (hash !== undefined) {
      urlInstance.hash = hash;
    }
    return urlInstance;
  },
  catch: (cause) => new UrlError({
    cause
  })
});
var baseUrl = () => {
  if ("location" in globalThis && globalThis.location !== undefined && globalThis.location.origin !== undefined && globalThis.location.pathname !== undefined) {
    return location.origin + location.pathname;
  }
  return;
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/HttpClientRequest.js
var TypeId23 = "~effect/http/HttpClientRequest";
var isHttpClientRequest = (u) => hasProperty(u, TypeId23);
var Proto7 = {
  [TypeId23]: TypeId23,
  ...BaseProto,
  toJSON() {
    return {
      _id: "HttpClientRequest",
      method: this.method,
      url: this.url,
      urlParams: this.urlParams,
      hash: this.hash,
      headers: redact(this.headers),
      body: this.body.toJSON()
    };
  },
  pipe() {
    return pipeArguments(this, arguments);
  }
};
function makeWith(method, url, urlParams, hash, headers, body) {
  const self = Object.create(Proto7);
  self.method = method;
  self.url = url;
  self.urlParams = urlParams;
  self.hash = hash;
  self.headers = headers;
  self.body = body;
  return self;
}
var empty9 = /* @__PURE__ */ makeWith("GET", "", empty7, /* @__PURE__ */ none2(), empty6, empty8);
var make19 = (method) => (url, options) => modify(empty9, {
  method,
  url,
  ...options ?? undefined
});
var get2 = /* @__PURE__ */ make19("GET");
var modify = /* @__PURE__ */ dual(2, (self, options) => {
  let result = self;
  if (options.method) {
    result = setMethod(result, options.method);
  }
  if (options.url) {
    result = setUrl(result, options.url);
  }
  if (options.headers) {
    result = setHeaders(result, options.headers);
  }
  if (options.urlParams) {
    result = setUrlParams(result, options.urlParams);
  }
  if (options.hash) {
    result = setHash(result, options.hash);
  }
  if (options.body) {
    result = setBody(result, options.body);
  }
  if (options.accept) {
    result = accept(result, options.accept);
  }
  if (options.acceptJson) {
    result = acceptJson(result);
  }
  return result;
});
var setMethod = /* @__PURE__ */ dual(2, (self, method) => makeWith(method, self.url, self.urlParams, self.hash, self.headers, self.body));
var setHeader = /* @__PURE__ */ dual(3, (self, key, value) => makeWith(self.method, self.url, self.urlParams, self.hash, set(self.headers, key, value), self.body));
var setHeaders = /* @__PURE__ */ dual(2, (self, input) => makeWith(self.method, self.url, self.urlParams, self.hash, setAll(self.headers, input), self.body));
var accept = /* @__PURE__ */ dual(2, (self, mediaType) => setHeader(self, "Accept", mediaType));
var acceptJson = /* @__PURE__ */ accept("application/json");
var setUrl = /* @__PURE__ */ dual(2, (self, url) => {
  if (typeof url === "string") {
    return makeWith(self.method, url, self.urlParams, self.hash, self.headers, self.body);
  }
  const clone = new URL(url.toString());
  const urlParams = fromInput2(clone.searchParams);
  const hash = fromNullishOr(clone.hash === "" ? undefined : clone.hash.slice(1));
  clone.search = "";
  clone.hash = "";
  return makeWith(self.method, clone.toString(), urlParams, hash, self.headers, self.body);
});
var setUrlParams = /* @__PURE__ */ dual(2, (self, input) => makeWith(self.method, self.url, setAll2(self.urlParams, input), self.hash, self.headers, self.body));
var setHash = /* @__PURE__ */ dual(2, (self, hash) => makeWith(self.method, self.url, self.urlParams, some2(hash), self.headers, self.body));
var setBody = /* @__PURE__ */ dual(2, (self, body) => {
  return makeWith(self.method, self.url, self.urlParams, self.hash, updateHeaders(self.headers, body), body);
});
var bodyUint8Array = /* @__PURE__ */ dual((args) => isHttpClientRequest(args[0]), (self, body, contentType) => setBody(self, uint8Array(body, contentType)));
var bodyText = /* @__PURE__ */ dual((args) => isHttpClientRequest(args[0]), (self, body, contentType) => setBody(self, text(body, contentType)));
var bodyFormData = /* @__PURE__ */ dual(2, (self, body) => setBody(self, formData(body)));

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/HttpIncomingMessage.js
var TypeId24 = "~effect/http/HttpIncomingMessage";
var inspect = (self, that) => {
  const contentType = self.headers["content-type"] ?? "";
  let body;
  if (contentType.includes("application/json")) {
    try {
      body = runSync2(self.json);
    } catch (_) {}
  } else if (contentType.includes("text/") || contentType.includes("urlencoded")) {
    try {
      body = runSync2(self.text);
    } catch (_) {}
  }
  const obj = {
    ...that,
    headers: redact(self.headers),
    remoteAddress: self.remoteAddress
  };
  if (body !== undefined) {
    obj.body = body;
  }
  return obj;
};

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/HttpClientResponse.js
var TypeId25 = "~effect/http/HttpClientResponse";
var fromWeb = (request, source) => new WebHttpClientResponse(request, source);
class WebHttpClientResponse extends Class2 {
  [TypeId24];
  [TypeId25];
  request;
  source;
  constructor(request, source) {
    super();
    this.request = request;
    this.source = source;
    this[TypeId24] = TypeId24;
    this[TypeId25] = TypeId25;
  }
  toJSON() {
    return inspect(this, {
      _id: "HttpClientResponse",
      request: this.request.toJSON(),
      status: this.status
    });
  }
  get status() {
    return this.source.status;
  }
  get headers() {
    return fromInput(this.source.headers);
  }
  cachedCookies;
  get cookies() {
    if (this.cachedCookies) {
      return this.cachedCookies;
    }
    return this.cachedCookies = fromSetCookie(this.source.headers.getSetCookie());
  }
  get remoteAddress() {
    return none2();
  }
  get stream() {
    return this.source.body ? fromReadableStream2({
      evaluate: () => this.source.body,
      onError: (cause) => new HttpClientError({
        reason: new DecodeError({
          request: this.request,
          response: this,
          cause
        })
      })
    }) : fail8(new HttpClientError({
      reason: new EmptyBodyError({
        request: this.request,
        response: this,
        description: "can not create stream from empty body"
      })
    }));
  }
  get json() {
    return flatMap2(this.text, (text) => try_3({
      try: () => text === "" ? null : JSON.parse(text),
      catch: (cause) => new HttpClientError({
        reason: new DecodeError({
          request: this.request,
          response: this,
          cause
        })
      })
    }));
  }
  textBody;
  get text() {
    return this.textBody ??= map7(this.arrayBuffer, (_) => new TextDecoder().decode(_));
  }
  get urlParamsBody() {
    return flatMap2(this.text, (_) => try_3({
      try: () => fromInput2(new URLSearchParams(_)),
      catch: (cause) => new HttpClientError({
        reason: new DecodeError({
          request: this.request,
          response: this,
          cause
        })
      })
    }));
  }
  formDataBody;
  get formData() {
    return this.formDataBody ??= tryPromise2({
      try: () => this.source.formData(),
      catch: (cause) => new HttpClientError({
        reason: new DecodeError({
          request: this.request,
          response: this,
          cause
        })
      })
    }).pipe(cached2, runSync2);
  }
  arrayBufferBody;
  get arrayBuffer() {
    if (this.arrayBufferBody) {
      return this.arrayBufferBody;
    }
    this.arrayBufferBody = tryPromise2({
      try: () => this.source.arrayBuffer(),
      catch: (cause) => new HttpClientError({
        reason: new DecodeError({
          request: this.request,
          response: this,
          cause
        })
      })
    }).pipe(cached2, runSync2);
    return this.arrayBufferBody;
  }
  pipe() {
    return pipeArguments(this, arguments);
  }
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/HttpTraceContext.js
var toHeaders = (span) => fromRecordUnsafe({
  b3: `${span.traceId}-${span.spanId}-${span.sampled ? "1" : "0"}${match(span.parent, {
    onNone: () => "",
    onSome: (parent) => `-${parent.spanId}`
  })}`,
  traceparent: `00-${span.traceId}-${span.spanId}-${span.sampled ? "01" : "00"}`
});

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/HttpClient.js
var TypeId26 = "~effect/http/HttpClient";
var HttpClient = /* @__PURE__ */ Service("effect/HttpClient");
var transformResponse = /* @__PURE__ */ dual(2, (self, f) => makeWith2((request) => f(self.postprocess(request)), self.preprocess));
var makeWith2 = (postprocess, preprocess) => {
  const self = Object.create(Proto8);
  self.preprocess = preprocess;
  self.postprocess = postprocess;
  self.execute = function(request) {
    return postprocess(preprocess(request));
  };
  return self;
};
var Proto8 = {
  [TypeId26]: TypeId26,
  pipe() {
    return pipeArguments(this, arguments);
  },
  ...BaseProto,
  toJSON() {
    return {
      _id: "effect/HttpClient"
    };
  },
  .../* @__PURE__ */ Object.fromEntries(/* @__PURE__ */ allShort.map(([fullMethod, method]) => [method, function(url, options) {
    return this.execute(make19(fullMethod)(url, options));
  }]))
};
var make20 = (f) => makeWith2((effect) => flatMap2(effect, (request) => withFiber2((fiber) => {
  const scopedController = scopedRequests.get(request);
  const controller = scopedController ?? new AbortController;
  const urlResult = make18(request.url, request.urlParams, getOrUndefined(request.hash));
  if (isFailure2(urlResult)) {
    return fail6(new HttpClientError({
      reason: new InvalidUrlError({
        request,
        cause: urlResult.failure
      })
    }));
  }
  const url = urlResult.success;
  const tracerDisabled = fiber.getRef(DisablePropagation) || fiber.getRef(TracerDisabledWhen)(request);
  if (tracerDisabled) {
    const effect = f(request, url, controller.signal, fiber);
    if (scopedController)
      return effect;
    return uninterruptibleMask2((restore) => matchCauseEffect2(restore(effect), {
      onSuccess(response) {
        responseRegistry.register(response, controller);
        return succeed5(new InterruptibleResponse(response, controller));
      },
      onFailure(cause) {
        if (hasInterrupts2(cause)) {
          controller.abort();
        }
        return failCause3(cause);
      }
    }));
  }
  return useSpan2(fiber.getRef(SpanNameGenerator)(request), {
    kind: "client"
  }, (span) => {
    span.attribute("http.request.method", request.method);
    span.attribute("server.address", url.origin);
    if (url.port !== "") {
      span.attribute("server.port", +url.port);
    }
    span.attribute("url.full", url.toString());
    span.attribute("url.path", url.pathname);
    span.attribute("url.scheme", url.protocol.slice(0, -1));
    const query = url.search.slice(1);
    if (query !== "") {
      span.attribute("url.query", query);
    }
    const redactedHeaderNames = fiber.getRef(CurrentRedactedNames);
    const headerFilter = fiber.getRef(TracerHeaderFilter);
    for (const name in request.headers) {
      if (!headerFilter(name, "request"))
        continue;
      span.attribute(`http.request.header.${name}`, isRedactedName(name, redactedHeaderNames) ? "<redacted>" : request.headers[name]);
    }
    request = fiber.getRef(TracerPropagationEnabled) ? setHeaders(request, toHeaders(span)) : request;
    return uninterruptibleMask2((restore) => restore(f(request, url, controller.signal, fiber)).pipe(withParentSpan2(span, {
      captureStackTrace: false
    }), matchCauseEffect2({
      onSuccess: (response) => {
        span.attribute("http.response.status_code", response.status);
        for (const name in response.headers) {
          if (!headerFilter(name, "response"))
            continue;
          span.attribute(`http.response.header.${name}`, isRedactedName(name, redactedHeaderNames) ? "<redacted>" : response.headers[name]);
        }
        if (scopedController)
          return succeed5(response);
        responseRegistry.register(response, controller);
        return succeed5(new InterruptibleResponse(response, controller));
      },
      onFailure(cause) {
        if (!scopedController && hasInterrupts2(cause)) {
          controller.abort();
        }
        return failCause3(cause);
      }
    })));
  });
})), succeed5);
var TracerDisabledWhen = /* @__PURE__ */ Reference("effect/http/HttpClient/TracerDisabledWhen", {
  defaultValue: () => constFalse
});
var TracerHeaderFilter = /* @__PURE__ */ Reference("effect/http/HttpClient/TracerHeaderFilter", {
  defaultValue: () => constTrue
});
var TracerPropagationEnabled = /* @__PURE__ */ Reference("effect/HttpClient/TracerPropagationEnabled", {
  defaultValue: constTrue
});
var SpanNameGenerator = /* @__PURE__ */ Reference("effect/http/HttpClient/SpanNameGenerator", {
  defaultValue: () => (request) => `http.client ${request.method}`
});
var layerMergedContext = (effect2) => effect(HttpClient)(contextWith2((context) => map7(effect2, (client) => transformResponse(client, updateContext2((input) => merge(context, input))))));
var responseRegistry = /* @__PURE__ */ (() => {
  if ("FinalizationRegistry" in globalThis && globalThis.FinalizationRegistry) {
    const registry = /* @__PURE__ */ new FinalizationRegistry((controller) => {
      controller.abort();
    });
    return {
      register(response, controller) {
        registry.register(response, controller, response);
      },
      unregister(response) {
        registry.unregister(response);
      }
    };
  }
  const timers = /* @__PURE__ */ new Map;
  return {
    register(response, controller) {
      timers.set(response, setTimeout(() => controller.abort(), 5000));
    },
    unregister(response) {
      const timer = timers.get(response);
      if (timer === undefined)
        return;
      clearTimeout(timer);
      timers.delete(response);
    }
  };
})();
var scopedRequests = /* @__PURE__ */ new WeakMap;

class InterruptibleResponse {
  original;
  controller;
  constructor(original, controller) {
    this.original = original;
    this.controller = controller;
  }
  [TypeId25] = TypeId25;
  [TypeId24] = TypeId24;
  applyInterrupt(effect) {
    return suspend2(() => {
      responseRegistry.unregister(this.original);
      return onInterrupt2(effect, () => sync2(() => {
        this.controller.abort();
      }));
    });
  }
  get request() {
    return this.original.request;
  }
  get status() {
    return this.original.status;
  }
  get headers() {
    return this.original.headers;
  }
  get cookies() {
    return this.original.cookies;
  }
  get remoteAddress() {
    return this.original.remoteAddress;
  }
  get formData() {
    return this.applyInterrupt(this.original.formData);
  }
  get text() {
    return this.applyInterrupt(this.original.text);
  }
  get json() {
    return this.applyInterrupt(this.original.json);
  }
  get urlParamsBody() {
    return this.applyInterrupt(this.original.urlParamsBody);
  }
  get arrayBuffer() {
    return this.applyInterrupt(this.original.arrayBuffer);
  }
  get stream() {
    return suspend4(() => {
      responseRegistry.unregister(this.original);
      return ensuring4(this.original.stream, sync2(() => {
        this.controller.abort();
      }));
    });
  }
  toJSON() {
    return this.original.toJSON();
  }
  [NodeInspectSymbol]() {
    return this.original[NodeInspectSymbol]();
  }
  pipe() {
    return pipeArguments(this, arguments);
  }
}

// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/http/FetchHttpClient.js
var Fetch = /* @__PURE__ */ Reference("effect/http/FetchHttpClient/Fetch", {
  defaultValue: () => globalThis.fetch
});

class RequestInit extends (/* @__PURE__ */ Service()("effect/http/FetchHttpClient/RequestInit")) {
}
var fetch = /* @__PURE__ */ make20((request, url, signal, fiber) => {
  const fetch = fiber.getRef(Fetch);
  const options = getOrUndefined2(fiber.context, RequestInit) ?? {};
  let headers = options.headers ? merge3(fromInput(options.headers), request.headers) : request.headers;
  if (headers["content-length"]) {
    headers = remove(headers, "content-length");
  }
  const send = (body) => map7(tryPromise2({
    try: () => fetch(url, {
      ...options,
      method: request.method,
      headers,
      body,
      duplex: request.body._tag === "Stream" ? "half" : undefined,
      signal
    }),
    catch: (cause) => new HttpClientError({
      reason: new TransportError2({
        request,
        cause
      })
    })
  }), (response) => fromWeb(request, response));
  switch (request.body._tag) {
    case "Raw":
    case "Uint8Array":
      return send(request.body.body);
    case "FormData":
      return send(request.body.formData);
    case "Stream":
      return flatMap2(toReadableStreamEffect(request.body.stream), send);
  }
  return send(undefined);
});
var layer = /* @__PURE__ */ layerMergedContext(/* @__PURE__ */ succeed5(fetch));
// core/packages/ai/src/utils/record.ts
var isRecord = (value) => typeof value === "object" && value !== null && !Array.isArray(value);

// core/packages/ai/src/schema/options.ts
var JsonSchema3 = Record(String4, Unknown2);
var mergeJsonRecords = (...items) => {
  const defined = items.filter((item) => item !== undefined);
  if (defined.length === 0)
    return;
  if (defined.length === 1 && Object.values(defined[0]).every((value) => value !== undefined))
    return defined[0];
  const result = {};
  for (const item of defined) {
    for (const [key, value] of Object.entries(item)) {
      if (value === undefined)
        continue;
      result[key] = isRecord(result[key]) && isRecord(value) ? mergeJsonRecords(result[key], value) : value;
    }
  }
  return Object.keys(result).length === 0 ? undefined : result;
};
var mergeStringRecords = (...items) => {
  const defined = items.filter((item) => item !== undefined);
  if (defined.length === 0)
    return;
  if (defined.length === 1)
    return defined[0];
  const result = Object.fromEntries(defined.flatMap((item) => Object.entries(item).filter((entry) => entry[1] !== undefined)));
  return Object.keys(result).length === 0 ? undefined : result;
};
var ProviderOptions = Record(String4, Unknown2);
var ProviderMetadata = Record(String4, Record(String4, Unknown2)).annotate({
  identifier: "LLM.ProviderMetadata"
});
var mergeProviderOptions = (...items) => mergeJsonRecords(...items);
var HttpTimeout = Union2([Number5.check(isGreaterThan2(0)), Literal2(false)]);
class HttpOptions extends Class4("AI.HttpOptions")({
  body: optional2(JsonSchema3),
  headers: optional2(Record(String4, String4)),
  query: optional2(Record(String4, String4)),
  timeout: optional2(HttpTimeout),
  headerTimeout: optional2(HttpTimeout),
  chunkTimeout: optional2(HttpTimeout)
}) {
}
((HttpOptions2) => {
  function make(input) {
    if (input === undefined || input instanceof HttpOptions)
      return input;
    return new HttpOptions(input);
  }
  HttpOptions2.make = make;
})(HttpOptions ||= {});
var mergeHttpOptions = (...items) => {
  const body = mergeJsonRecords(...items.map((item) => item?.body));
  const headers = mergeStringRecords(...items.map((item) => item?.headers));
  const query = mergeStringRecords(...items.map((item) => item?.query));
  const timeout = items.findLast((item) => item?.timeout !== undefined)?.timeout;
  const headerTimeout = items.findLast((item) => item?.headerTimeout !== undefined)?.headerTimeout;
  const chunkTimeout = items.findLast((item) => item?.chunkTimeout !== undefined)?.chunkTimeout;
  if (!body && !headers && !query && timeout === undefined && headerTimeout === undefined && chunkTimeout === undefined)
    return;
  return new HttpOptions({ body, headers, query, timeout, headerTimeout, chunkTimeout });
};

class GenerationOptions extends Class4("LLM.GenerationOptions")({
  maxTokens: optional2(Number5),
  temperature: optional2(Number5),
  topP: optional2(Number5),
  topK: optional2(Number5),
  frequencyPenalty: optional2(Number5),
  presencePenalty: optional2(Number5),
  seed: optional2(Number5),
  stop: optional2(ArraySchema(String4))
}) {
}
((GenerationOptions2) => {
  GenerationOptions2.make = (input = {}) => input instanceof GenerationOptions ? input : new GenerationOptions(input);
})(GenerationOptions ||= {});
var latestGeneration = (items, key) => items.findLast((item) => item?.[key] !== undefined)?.[key];
var mergeGenerationOptions = (...items) => {
  const result = new GenerationOptions({
    maxTokens: latestGeneration(items, "maxTokens"),
    temperature: latestGeneration(items, "temperature"),
    topP: latestGeneration(items, "topP"),
    topK: latestGeneration(items, "topK"),
    frequencyPenalty: latestGeneration(items, "frequencyPenalty"),
    presencePenalty: latestGeneration(items, "presencePenalty"),
    seed: latestGeneration(items, "seed"),
    stop: latestGeneration(items, "stop")
  });
  return Object.values(result).some((value) => value !== undefined) ? result : undefined;
};

class LanguageModelDefaults extends Class4("LLM.LanguageModelDefaults")({
  generation: optional2(GenerationOptions),
  providerOptions: optional2(ProviderOptions),
  http: optional2(HttpOptions)
}) {
}
((LanguageModelDefaults2) => {
  LanguageModelDefaults2.make = (input) => {
    if (input instanceof LanguageModelDefaults)
      return input;
    return new LanguageModelDefaults({
      generation: input.generation === undefined ? undefined : GenerationOptions.make(input.generation),
      providerOptions: input.providerOptions,
      http: HttpOptions.make(input.http)
    });
  };
})(LanguageModelDefaults ||= {});
var ReasoningEffort = declare((value) => typeof value === "string", { title: "ReasoningEffort" });
var LanguageModelSanitizerCompatibility = Literals(["gemini", "moonshot", "none"]);
var LanguageModelMaxTokensFieldCompatibility = Literals(["max_completion_tokens", "max_tokens"]);

class LanguageModelCompatibility extends Class4("LLM.LanguageModelCompatibility")({
  sanitizer: optional2(LanguageModelSanitizerCompatibility),
  reasoningField: optional2(String4),
  requireReasoning: optional2(Boolean3),
  maxTokensField: optional2(LanguageModelMaxTokensFieldCompatibility),
  requireFinishReason: optional2(Boolean3),
  requireAssistantAfterTool: optional2(Boolean3),
  supportsStore: optional2(Boolean3),
  supportsUsageInStreaming: optional2(Boolean3),
  supportsStrictMode: optional2(Boolean3),
  supportsPromptCacheKey: optional2(Boolean3),
  zaiToolStream: optional2(Boolean3),
  requireSignature: optional2(Boolean3),
  supportsThinkingBlockBinding: optional2(Boolean3),
  supportsEffortUpdates: optional2(Boolean3)
}) {
}
((LanguageModelCompatibility2) => {
  LanguageModelCompatibility2.make = (input) => input instanceof LanguageModelCompatibility ? input : new LanguageModelCompatibility(input);
})(LanguageModelCompatibility ||= {});

class LanguageModel {
  id;
  provider;
  route;
  defaults;
  compatibility;
  constructor(input) {
    this.id = input.id;
    this.provider = input.provider;
    this.route = input.route;
    this.defaults = input.defaults;
    this.compatibility = input.compatibility;
  }
  static make(input) {
    return new LanguageModel({
      id: ModelID.make(input.id),
      provider: ProviderID.make(input.provider),
      route: input.route,
      defaults: input.defaults === undefined ? undefined : LanguageModelDefaults.make(input.defaults),
      compatibility: input.compatibility === undefined ? undefined : LanguageModelCompatibility.make(input.compatibility)
    });
  }
  static input(model) {
    return {
      id: model.id,
      provider: model.provider,
      route: model.route,
      defaults: model.defaults,
      compatibility: model.compatibility
    };
  }
  static update(model, patch) {
    if (Object.keys(patch).length === 0)
      return model;
    return LanguageModel.make({
      ...LanguageModel.input(model),
      ...patch,
      route: patch.route ?? model.route
    });
  }
}
var LanguageModelSchema = declare((value) => value instanceof LanguageModel, {
  expected: "LLM.LanguageModel"
});

class CacheHint extends Class4("LLM.CacheHint")({
  type: Literals(["ephemeral", "persistent"]),
  ttlSeconds: optional2(Number5)
}) {
}
var CachePolicyObject = Struct({
  tools: optional2(Boolean3),
  system: optional2(Boolean3),
  messages: optional2(Union2([
    Literal2("latest-user-message"),
    Literal2("latest-assistant"),
    Struct({ tail: Natural })
  ])),
  ttlSeconds: optional2(Number5)
});
var CachePolicy = Union2([Literal2("auto"), Literal2("none"), CachePolicyObject]);
// core/packages/ai/src/route/executor-service.ts
class RequestExecutorService extends Service()("@opencode/AI/RequestExecutor") {
}
var Service2 = RequestExecutorService;

// core/packages/ai/src/utils/media-type.ts
var ascii = (bytes, start, end) => String.fromCharCode(...bytes.subarray(start, end));
var startsWith = (bytes, prefix) => bytes.length >= prefix.length && prefix.every((value, index) => bytes[index] === value);
var detectMediaType = (bytes) => {
  if (startsWith(bytes, [137, 80, 78, 71, 13, 10, 26, 10]))
    return "image/png";
  if (startsWith(bytes, [255, 216, 255]))
    return "image/jpeg";
  if (startsWith(bytes, [71, 73, 70, 56]))
    return "image/gif";
  if (bytes.length >= 12 && ascii(bytes, 0, 4) === "RIFF") {
    const riffType = ascii(bytes, 8, 12);
    if (riffType === "WEBP")
      return "image/webp";
    if (riffType === "WAVE")
      return "audio/wav";
  }
  if (startsWith(bytes, [37, 80, 68, 70]))
    return "application/pdf";
  if (bytes.length >= 12 && ascii(bytes, 4, 8) === "ftyp")
    return "video/mp4";
  if (startsWith(bytes, [26, 69, 223, 163]))
    return "video/webm";
  if (startsWith(bytes, [73, 68, 51]))
    return "audio/mpeg";
  if (bytes.length >= 2 && bytes[0] === 255 && (bytes[1] & 224) === 224)
    return (bytes[1] & 6) === 0 ? "audio/aac" : "audio/mpeg";
  if (startsWith(bytes, [79, 103, 103, 83]))
    return "audio/ogg";
  if (startsWith(bytes, [102, 76, 97, 67]))
    return "audio/flac";
  return;
};

// core/packages/ai/src/media.ts
var OCTET_STREAM = "application/octet-stream";
var BytesSource = Struct({
  type: Literal2("bytes"),
  data: Uint8Array2,
  mediaType: String4
});
var Base64Source = Struct({
  type: Literal2("base64"),
  data: String4,
  mediaType: String4
});
var UrlSource = Struct({
  type: Literal2("url"),
  url: String4,
  mediaType: optional2(String4),
  expiresAt: optional2(Number5)
});
var RefSource = Struct({
  type: Literal2("ref"),
  provider: ProviderID,
  id: String4,
  mediaType: optional2(String4)
});
var Source = Union2([BytesSource, Base64Source, UrlSource, RefSource]).pipe(toTaggedUnion("type")).annotate({ identifier: "Media.Source" });
var AspectRatio = declare((value) => typeof value === "string" && /^\d+(?:\.\d+)?:\d+(?:\.\d+)?$/.test(value), { title: "Media.AspectRatio" });
var Kind = Literals(["image", "video", "audio", "document", "other"]);
var kindOf = (mediaType) => {
  const lower = mediaType.toLowerCase();
  if (lower.startsWith("image/"))
    return "image";
  if (lower.startsWith("video/"))
    return "video";
  if (lower.startsWith("audio/"))
    return "audio";
  if (lower === "application/pdf" || lower.startsWith("text/"))
    return "document";
  return "other";
};
var Info = Struct({
  width: optional2(Number5),
  height: optional2(Number5),
  durationSeconds: optional2(Number5),
  sampleRate: optional2(Number5),
  channels: optional2(Number5),
  encoding: optional2(String4),
  format: optional2(String4)
}).annotate({ identifier: "Media.Info" });
var Notice = Struct({
  type: Literals(["moderated", "filtered", "other"]),
  message: String4,
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "Media.Notice" });
var invalid2 = (message, cause) => new AIError({ reason: new InvalidRequestError({ message, cause }) });

class Asset {
  source;
  mediaType;
  kind;
  info;
  expiresAt;
  providerMetadata;
  headers;
  #bytes;
  #base64;
  constructor(input) {
    this.source = input.source;
    this.mediaType = input.source.mediaType ?? (input.source.type === "bytes" ? detectMediaType(input.source.data) : undefined) ?? OCTET_STREAM;
    this.kind = kindOf(this.mediaType);
    this.info = input.info;
    this.expiresAt = input.source.type === "url" ? input.source.expiresAt : undefined;
    this.providerMetadata = input.providerMetadata;
    this.headers = input.source.type === "url" ? input.headers : undefined;
  }
  inline() {
    const source = this.source;
    if (source.type !== "bytes" && source.type !== "base64")
      return;
    const base64 = source.type === "base64" ? source.data : this.#base64 ??= encodeBase64(source.data);
    const mime = this.mediaType.toLowerCase();
    return { mime, base64, dataUrl: `data:${mime};base64,${base64}` };
  }
  bytes() {
    return suspend2(() => {
      const source = this.source;
      if (source.type === "bytes")
        return succeed5(source.data);
      if (this.#bytes !== undefined)
        return succeed5(this.#bytes);
      if (source.type === "ref")
        return fail6(invalid2(`Cannot materialize provider ref ${source.provider}:${source.id}`));
      const decoded = source.type === "base64" ? fromResult2(decodeBase64(source.data)).pipe(mapError2((cause) => invalid2(`Media asset contains invalid base64 data`, cause))) : download(source, this.headers);
      return decoded.pipe(tap2((data) => sync2(() => this.#bytes = data)));
    });
  }
  base64() {
    return suspend2(() => {
      const source = this.source;
      if (source.type === "base64")
        return succeed5(source.data);
      if (this.#base64 !== undefined)
        return succeed5(this.#base64);
      return this.bytes().pipe(map7((data) => this.#base64 = encodeBase64(data)));
    });
  }
  dataUrl() {
    return this.base64().pipe(map7((data) => `data:${this.mediaType};base64,${data}`));
  }
  toJSON() {
    const source = this.source;
    return {
      source: source.type === "bytes" ? { ...source, data: encodeBase64(source.data) } : source,
      info: this.info,
      providerMetadata: this.providerMetadata
    };
  }
  materialize() {
    if (this.source.type === "bytes" || this.source.type === "base64")
      return succeed5(this);
    return this.bytes().pipe(map7((data) => bytes(data, this.source.mediaType, { info: this.info, providerMetadata: this.providerMetadata })));
  }
}
var AssetEncoded = Struct({
  source: Source,
  info: optional2(Info),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "Media.AssetEncoded" });
var encodeAsset = (asset) => ({
  source: asset.source,
  info: asset.info,
  providerMetadata: asset.providerMetadata
});
var AssetInstance = declare((value) => value instanceof Asset, {
  expected: "Media.Asset"
});
var AssetSchema = AssetEncoded.pipe(decodeTo2(AssetInstance, {
  decode: transform((encoded) => new Asset(encoded)),
  encode: transform(encodeAsset)
}));
var download = fn2("Media.download")(function* (source, headers) {
  const executor = yield* Service2;
  const response = yield* executor.execute(get2(source.url).pipe(setHeaders(headers ?? {})));
  const buffer = yield* response.arrayBuffer.pipe(mapError2((cause) => new AIError({
    reason: new InvalidProviderOutputError({
      message: `Failed to read media from ${source.url}`,
      http: new HttpContext({ url: response.request.url, status: response.status, headers: response.headers }),
      cause
    })
  })));
  return new Uint8Array(buffer);
});
var from = (source, options) => new Asset({ ...options, source });
var bytes = (data, mediaType, options) => from({ type: "bytes", data, mediaType: mediaType ?? detectMediaType(data) ?? OCTET_STREAM }, options);

// core/packages/ai/src/schema/messages.ts
var MessageRole = Literals(["system", "user", "assistant", "tool"]);
var systemPartSchema = Struct({
  type: Literal2("text"),
  text: String4,
  cache: optional2(CacheHint),
  metadata: optional2(Record(String4, Unknown2))
}).annotate({ identifier: "LLM.SystemPart" });
var makeSystemPart = (text) => ({ type: "text", text });
var SystemPart = Object.assign(systemPartSchema, {
  make: makeSystemPart,
  content: (input) => {
    if (input === undefined)
      return [];
    return typeof input === "string" ? [makeSystemPart(input)] : Array.isArray(input) ? [...input] : [input];
  }
});
var TextPart = Struct({
  type: Literal2("text"),
  text: String4,
  cache: optional2(CacheHint),
  metadata: optional2(Record(String4, Unknown2)),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Content.Text" });
var MediaPart = Struct({
  type: Literal2("media"),
  media: AssetSchema,
  filename: optional2(String4),
  cache: optional2(CacheHint),
  metadata: optional2(Record(String4, Unknown2)),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Content.Media" });
var toolResultValueSchema = Union2([
  Struct({
    type: Literal2("json"),
    value: Unknown2
  }),
  Struct({
    type: Literal2("text"),
    value: Unknown2
  }),
  Struct({
    type: Literal2("error"),
    value: Unknown2
  }),
  Struct({
    type: Literal2("content"),
    value: ArraySchema(Content)
  })
]).annotate({ identifier: "LLM.ToolResult" });
var isToolResultValue = is2(toolResultValueSchema);
var ToolResultValue = Object.assign(toolResultValueSchema, {
  is: isToolResultValue,
  make: (value, type = "json") => {
    if (isToolResultValue(value))
      return value;
    if (type === "content")
      return { type, value: Array.isArray(value) ? value : [] };
    return { type, value };
  }
});
var ToolOutput = Object.assign(Struct({
  structured: Unknown2,
  content: ArraySchema(Content)
}).annotate({ identifier: "LLM.ToolOutput" }), {
  make: (structured, content = []) => ({ structured, content }),
  fromResultValue: (result) => {
    switch (result.type) {
      case "json":
        return { structured: result.value, content: [] };
      case "text":
        return { structured: {}, content: [{ type: "text", text: toolResultText(result.value) }] };
      case "content":
        return { structured: {}, content: result.value };
      case "error":
        return;
    }
  },
  toResultValue: (output) => {
    if (output.content.length === 0)
      return { type: "json", value: output.structured };
    if (output.content.length === 1 && output.content[0]?.type === "text")
      return { type: "text", value: output.content[0].text };
    return { type: "content", value: output.content };
  }
});
var toolResultText = (value) => {
  if (typeof value === "string")
    return value;
  try {
    return JSON.stringify(value) ?? String(value);
  } catch {
    return String(value);
  }
};
var ToolCallPart = Object.assign(Struct({
  type: Literal2("tool-call"),
  id: String4,
  name: String4,
  namespace: optional2(String4),
  input: Unknown2,
  providerExecuted: optional2(Boolean3),
  cache: optional2(CacheHint),
  metadata: optional2(Record(String4, Unknown2)),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Content.ToolCall" }), {
  make: (input) => ({ type: "tool-call", ...input })
});
var ToolResultPart = Object.assign(Struct({
  type: Literal2("tool-result"),
  id: String4,
  name: String4,
  namespace: optional2(String4),
  result: ToolResultValue,
  context: optional2(ArraySchema(TextPart)),
  providerExecuted: optional2(Boolean3),
  cache: optional2(CacheHint),
  metadata: optional2(Record(String4, Unknown2)),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Content.ToolResult" }), {
  make: (input) => ({
    type: "tool-result",
    id: input.id,
    name: input.name,
    namespace: input.namespace,
    result: ToolResultValue.make(input.result, input.resultType),
    context: input.context,
    providerExecuted: input.providerExecuted,
    cache: input.cache,
    metadata: input.metadata,
    providerMetadata: input.providerMetadata
  })
});
var ReasoningPart = Struct({
  type: Literal2("reasoning"),
  text: String4,
  encrypted: optional2(String4),
  cache: optional2(CacheHint),
  metadata: optional2(Record(String4, Unknown2)),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Content.Reasoning" });
var compactionPartSchema = Struct({
  type: Literal2("compaction"),
  provider: ProviderID,
  id: optional2(String4),
  encrypted: optional2(String4),
  text: optional2(NullOr(String4))
}).pipe(refine((part) => part.encrypted !== undefined !== (part.text !== undefined), { message: "Compaction requires either encrypted content or a summary" })).annotate({ identifier: "LLM.Content.Compaction" });
var CompactionPart = Object.assign(compactionPartSchema, {
  make: (input) => decodeUnknownSync(compactionPartSchema)({ type: "compaction", ...input })
});
var EffortPart = Struct({
  type: Literal2("effort"),
  effort: optional2(ReasoningEffort),
  previous: optional2(ReasoningEffort)
}).annotate({ identifier: "LLM.Content.Effort" });
var ContentPart = Union2([
  TextPart,
  MediaPart,
  ToolCallPart,
  ToolResultPart,
  ReasoningPart,
  CompactionPart,
  EffortPart
]).pipe(toTaggedUnion("type"));

class Message extends Class4("LLM.Message")({
  id: optional2(String4),
  role: MessageRole,
  content: ArraySchema(ContentPart),
  metadata: optional2(Record(String4, Unknown2)),
  providerMetadata: optional2(ProviderMetadata),
  native: optional2(Record(String4, Unknown2))
}) {
}
((Message2) => {
  Message2.text = (value) => ({ type: "text", text: value });
  Message2.media = (asset, options) => ({
    type: "media",
    media: asset,
    ...options
  });
  Message2.content = (input) => typeof input === "string" ? [Message2.text(input)] : Array.isArray(input) ? [...input] : [input];
  Message2.make = (input) => {
    if (input instanceof Message)
      return input;
    return new Message({ ...input, content: Message2.content(input.content) });
  };
  Message2.user = (content) => Message2.make({ role: "user", content });
  Message2.assistant = (content) => Message2.make({ role: "assistant", content });
  Message2.system = (content) => Message2.make({ role: "system", content });
  Message2.effort = (input) => Message2.make({ role: "system", content: [{ type: "effort", effort: input.effort, previous: input.previous }] });
  Message2.tool = (result) => Message2.make({ role: "tool", content: ["type" in result ? result : ToolResultPart.make(result)] });
})(Message ||= {});
var toolDefinitionFields = {
  name: String4,
  description: String4,
  inputSchema: JsonSchema3,
  outputSchema: optional2(JsonSchema3),
  cache: optional2(CacheHint),
  metadata: optional2(Record(String4, Unknown2)),
  native: optional2(Record(String4, Unknown2))
};

class ToolDefinition extends Class4("LLM.ToolDefinition")({
  type: Literal2("tool"),
  ...toolDefinitionFields
}) {
  constructor(input) {
    super({ ...input, type: "tool" });
  }
}
((ToolDefinition2) => {
  ToolDefinition2.make = (input) => input instanceof ToolDefinition ? input : new ToolDefinition(input);
})(ToolDefinition ||= {});
var ToolNamespace = Object.assign(Struct({
  type: Literal2("namespace"),
  name: String4,
  description: optional2(UndefinedOr(String4)),
  tools: ArraySchema(suspend5(() => ToolEntry))
}).annotate({ identifier: "LLM.ToolNamespace" }), {
  make: (input) => ({
    ...input,
    type: "namespace",
    tools: input.tools.map(ToolEntry.make)
  })
});
var ToolEntry = Object.assign(Union2([ToolDefinition, ToolNamespace]).pipe(toTaggedUnion("type"), annotate2({ identifier: "LLM.ToolEntry" })), {
  make: (input) => ("type" in input) && input.type === "namespace" ? ToolNamespace.make(input) : ToolDefinition.make(input)
});

class ToolChoice extends Class4("LLM.ToolChoice")({
  type: Literals(["auto", "none", "required", "tool"]),
  name: optional2(String4),
  disableParallelToolUse: optional2(Boolean3)
}) {
}
((ToolChoice2) => {
  const isMode = (value) => value === "auto" || value === "none" || value === "required";
  ToolChoice2.named = (value) => new ToolChoice({ type: "tool", name: value });
  ToolChoice2.make = (input) => {
    if (input instanceof ToolChoice)
      return input;
    if (input instanceof ToolDefinition)
      return ToolChoice2.named(input.name);
    if (typeof input === "string")
      return isMode(input) ? new ToolChoice({ type: input }) : ToolChoice2.named(input);
    return new ToolChoice(input);
  };
})(ToolChoice ||= {});
var requestSchema = Struct({
  id: optional2(String4),
  model: LanguageModelSchema,
  system: ArraySchema(SystemPart),
  messages: ArraySchema(Message),
  tools: ArraySchema(ToolEntry),
  toolChoice: optional2(ToolChoice),
  generation: optional2(GenerationOptions),
  providerOptions: optional2(ProviderOptions),
  http: optional2(HttpOptions),
  cache: optional2(CachePolicy),
  promptCacheKey: optional2(String4),
  metadata: optional2(Record(String4, Unknown2))
});

class LLMRequest extends Class4("LLM.Request")(requestSchema.fields) {
  constructor(input) {
    super(input);
  }
}
((LLMRequest2) => {
  LLMRequest2.input = (request) => ({
    id: request.id,
    model: request.model,
    system: request.system,
    messages: request.messages,
    tools: request.tools,
    toolChoice: request.toolChoice,
    generation: request.generation,
    providerOptions: request.providerOptions,
    http: request.http,
    cache: request.cache,
    promptCacheKey: request.promptCacheKey,
    metadata: request.metadata
  });
  function update(request, patch) {
    if (Object.keys(patch).length === 0)
      return request;
    return new LLMRequest({
      ...LLMRequest2.input(request),
      ...patch,
      model: patch.model ?? request.model
    });
  }
  LLMRequest2.update = update;
})(LLMRequest ||= {});
// core/packages/schema/src/llm.ts
var FinishReason = Literals(["stop", "length", "tool-calls", "content-filter", "error", "unknown"]);

// core/packages/ai/src/schema/events.ts
var FinishReason2 = FinishReason;

class Usage extends Class4("AI.Usage")({
  contextTokens: optional2(Number5),
  inputTokens: optional2(Number5),
  outputTokens: optional2(Number5),
  nonCachedInputTokens: optional2(Number5),
  cacheReadInputTokens: optional2(Number5),
  cacheWriteInputTokens: optional2(Number5),
  reasoningTokens: optional2(Number5),
  totalTokens: optional2(Number5),
  providerMetadata: optional2(ProviderMetadata)
}) {
  get visibleOutputTokens() {
    return Math.max(0, (this.outputTokens ?? 0) - (this.reasoningTokens ?? 0));
  }
  static from(input) {
    return input instanceof Usage ? input : new Usage(input);
  }
}
var MediaUsage = Union2([
  Struct({
    type: Literal2("tokens"),
    input: optional2(Number5),
    output: optional2(Number5),
    total: optional2(Number5),
    details: optional2(Record(String4, Unknown2))
  }),
  Struct({ type: Literal2("seconds"), seconds: Number5 }),
  Struct({ type: Literal2("characters"), characters: Number5 }),
  Struct({ type: Literal2("credits"), credits: Number5 }),
  Struct({ type: Literal2("compute"), seconds: Number5 })
]).pipe(toTaggedUnion("type")).annotate({ identifier: "AI.MediaUsage" });

class CompactionResponse extends Class4("LLM.CompactionResponse")({
  replacement: ArraySchema(Message),
  usage: optional2(Usage)
}) {
}

class CompactionCheckpointResponse extends Class4("LLM.CompactionCheckpointResponse")({
  checkpoint: CompactionPart.pipe(refine((part) => part.encrypted !== undefined && part.encrypted.length > 0, { message: "A checkpoint response requires encrypted compaction content" })),
  responseID: String4.check(isPattern2(/\S/)),
  usage: optional2(Usage)
}) {
}
var StepStart = Struct({
  type: tag("step-start"),
  index: Number5
}).annotate({ identifier: "LLM.Event.StepStart" });
var TextStart = Struct({
  type: tag("text-start"),
  id: ContentBlockID,
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.TextStart" });
var TextDelta = Struct({
  type: tag("text-delta"),
  id: ContentBlockID,
  text: String4,
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.TextDelta" });
var TextEnd = Struct({
  type: tag("text-end"),
  id: ContentBlockID,
  text: optional2(String4),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.TextEnd" });
var ReasoningStart = Struct({
  type: tag("reasoning-start"),
  id: ContentBlockID,
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.ReasoningStart" });
var ReasoningDelta = Struct({
  type: tag("reasoning-delta"),
  id: ContentBlockID,
  text: String4,
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.ReasoningDelta" });
var ReasoningEnd = Struct({
  type: tag("reasoning-end"),
  id: ContentBlockID,
  text: optional2(String4),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.ReasoningEnd" });
var ToolInputStart = Struct({
  type: tag("tool-input-start"),
  id: ToolCallID,
  name: String4,
  namespace: optional2(String4),
  providerExecuted: optional2(Boolean3),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.ToolInputStart" });
var ToolInputDelta = Struct({
  type: tag("tool-input-delta"),
  id: ToolCallID,
  name: String4,
  namespace: optional2(String4),
  text: String4,
  input: optional2(Unknown2)
}).annotate({ identifier: "LLM.Event.ToolInputDelta" });
var ToolInputEnd = Struct({
  type: tag("tool-input-end"),
  id: ToolCallID,
  name: String4,
  namespace: optional2(String4),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.ToolInputEnd" });
var ToolInputError = Struct({
  type: tag("tool-input-error"),
  id: ToolCallID,
  name: String4,
  namespace: optional2(String4),
  raw: String4
}).annotate({ identifier: "LLM.Event.ToolInputError" });
var ToolCall = Struct({
  type: tag("tool-call"),
  id: ToolCallID,
  name: String4,
  namespace: optional2(String4),
  input: Unknown2,
  providerExecuted: optional2(Boolean3),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.ToolCall" });
var ToolResult = Struct({
  type: tag("tool-result"),
  id: ToolCallID,
  name: String4,
  namespace: optional2(String4),
  result: ToolResultValue,
  output: optional2(ToolOutput),
  providerExecuted: optional2(Boolean3),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.ToolResult" });
var ToolError = Struct({
  type: tag("tool-error"),
  id: ToolCallID,
  name: String4,
  namespace: optional2(String4),
  message: String4,
  error: optional2(Defect()),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.ToolError" });
var FinishReasonDetails = Struct({
  normalized: FinishReason2,
  raw: optional2(String4),
  category: optional2(String4),
  explanation: optional2(String4)
}).annotate({ identifier: "LLM.FinishReasonDetails" });
var StepFinish = Struct({
  type: tag("step-finish"),
  index: Number5,
  reason: FinishReasonDetails,
  usage: optional2(Usage),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.StepFinish" });
var Finish = Struct({
  type: tag("finish"),
  reason: FinishReasonDetails,
  usage: optional2(Usage),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.Finish" });
var MediaEvent = Struct({
  type: tag("media"),
  media: AssetSchema,
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.Media" });
var ProviderErrorEvent = Struct({
  type: tag("provider-error"),
  message: String4,
  classification: optional2(ProviderFailureClassification),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "LLM.Event.ProviderError" });
var llmEventTagged = Union2([
  CompactionPart,
  StepStart,
  TextStart,
  TextDelta,
  TextEnd,
  ReasoningStart,
  ReasoningDelta,
  ReasoningEnd,
  ToolInputStart,
  ToolInputDelta,
  ToolInputEnd,
  ToolInputError,
  ToolCall,
  ToolResult,
  ToolError,
  MediaEvent,
  StepFinish,
  Finish,
  ProviderErrorEvent
]).pipe(toTaggedUnion("type"));
var contentBlockID = (value) => ContentBlockID.make(value);
var toolCallID = (value) => ToolCallID.make(value);
var LLMEvent = Object.assign(llmEventTagged, {
  compaction: CompactionPart.make,
  stepStart: StepStart.make,
  textStart: (input) => TextStart.make({ ...input, id: contentBlockID(input.id) }),
  textDelta: (input) => TextDelta.make({ ...input, id: contentBlockID(input.id) }),
  textEnd: (input) => TextEnd.make({ ...input, id: contentBlockID(input.id) }),
  reasoningStart: (input) => ReasoningStart.make({ ...input, id: contentBlockID(input.id) }),
  reasoningDelta: (input) => ReasoningDelta.make({ ...input, id: contentBlockID(input.id) }),
  reasoningEnd: (input) => ReasoningEnd.make({ ...input, id: contentBlockID(input.id) }),
  toolInputStart: (input) => ToolInputStart.make({ ...input, id: toolCallID(input.id) }),
  toolInputDelta: (input) => ToolInputDelta.make({ ...input, id: toolCallID(input.id) }),
  toolInputEnd: (input) => ToolInputEnd.make({ ...input, id: toolCallID(input.id) }),
  toolInputError: (input) => ToolInputError.make({ ...input, id: toolCallID(input.id) }),
  toolCall: (input) => ToolCall.make({ ...input, id: toolCallID(input.id) }),
  toolResult: (input) => ToolResult.make({
    ...input,
    id: toolCallID(input.id),
    output: input.output === undefined ? undefined : ToolOutput.make(input.output.structured, input.output.content)
  }),
  toolError: (input) => ToolError.make({ ...input, id: toolCallID(input.id) }),
  media: MediaEvent.make,
  stepFinish: (input) => StepFinish.make({
    ...input,
    usage: input.usage === undefined ? undefined : Usage.from(input.usage)
  }),
  finish: (input) => Finish.make({
    ...input,
    usage: input.usage === undefined ? undefined : Usage.from(input.usage)
  }),
  providerError: ProviderErrorEvent.make,
  is: {
    compaction: llmEventTagged.guards.compaction,
    stepStart: llmEventTagged.guards["step-start"],
    textStart: llmEventTagged.guards["text-start"],
    textDelta: llmEventTagged.guards["text-delta"],
    textEnd: llmEventTagged.guards["text-end"],
    reasoningStart: llmEventTagged.guards["reasoning-start"],
    reasoningDelta: llmEventTagged.guards["reasoning-delta"],
    reasoningEnd: llmEventTagged.guards["reasoning-end"],
    toolInputStart: llmEventTagged.guards["tool-input-start"],
    toolInputDelta: llmEventTagged.guards["tool-input-delta"],
    toolInputEnd: llmEventTagged.guards["tool-input-end"],
    toolInputError: llmEventTagged.guards["tool-input-error"],
    toolCall: llmEventTagged.guards["tool-call"],
    toolResult: llmEventTagged.guards["tool-result"],
    toolError: llmEventTagged.guards["tool-error"],
    media: llmEventTagged.guards.media,
    stepFinish: llmEventTagged.guards["step-finish"],
    finish: llmEventTagged.guards.finish,
    providerError: llmEventTagged.guards["provider-error"]
  }
});
var joinFragments = (events, isDelta, isEnd) => {
  const order = [];
  const parts = new Map;
  for (const event of events) {
    if (isDelta(event)) {
      if (!parts.has(event.id))
        order.push(event.id);
      parts.set(event.id, (parts.get(event.id) ?? "") + event.text);
    }
    if (isEnd(event) && event.text !== undefined) {
      if (!parts.has(event.id))
        order.push(event.id);
      parts.set(event.id, event.text);
    }
  }
  return order.map((id) => parts.get(id)).join("");
};
var responseText = (events) => joinFragments(events, LLMEvent.is.textDelta, LLMEvent.is.textEnd);
var responseReasoning = (events) => joinFragments(events, LLMEvent.is.reasoningDelta, LLMEvent.is.reasoningEnd);
var responseUsage = (events) => events.reduce((usage, event) => ("usage" in event) && event.usage !== undefined ? event.usage : usage, undefined);
var emptyResponseState = () => ({
  events: [],
  message: Message.assistant([]),
  textParts: {},
  reasoningParts: {},
  toolInputs: {}
});
var appendEvent = (state, event) => {
  const events = [...state.events, event];
  if (LLMEvent.is.finish(event)) {
    return {
      ...state,
      events,
      usage: event.usage ?? state.usage,
      finishReason: event.reason
    };
  }
  if (LLMEvent.is.providerError(event)) {
    return {
      ...state,
      events,
      finishReason: state.finishReason ?? { normalized: "error" }
    };
  }
  return {
    ...state,
    events,
    usage: "usage" in event && event.usage !== undefined ? event.usage : state.usage
  };
};
var textContent = (text, providerMetadata) => providerMetadata === undefined ? { type: "text", text } : { type: "text", text, providerMetadata };
var reasoningContent = (text, providerMetadata) => providerMetadata === undefined ? { type: "reasoning", text } : { type: "reasoning", text, providerMetadata };
var contentWith = (state, content) => ({
  ...state,
  message: Message.assistant(content)
});
var appendContent = (state, part) => contentWith(state, [...state.message.content, part]);
var replaceContent = (state, index, part) => contentWith(state, state.message.content.map((item, itemIndex) => itemIndex === index ? part : item));
var ensureText = (state, id, providerMetadata) => {
  if (state.textParts[id])
    return state;
  return {
    ...appendContent(state, textContent("", providerMetadata)),
    textParts: {
      ...state.textParts,
      [id]: { contentIndex: state.message.content.length, text: "", providerMetadata }
    }
  };
};
var reduceTextDelta = (state, event) => {
  const started = ensureText(state, event.id, event.providerMetadata);
  const current = started.textParts[event.id];
  if (!current)
    return started;
  const text = current.text + event.text;
  const providerMetadata = event.providerMetadata ?? current.providerMetadata;
  return {
    ...replaceContent(started, current.contentIndex, textContent(text, providerMetadata)),
    textParts: { ...started.textParts, [event.id]: { ...current, text, providerMetadata } }
  };
};
var reduceTextEnd = (state, event) => {
  const current = state.textParts[event.id];
  if (!current)
    return state;
  const text = event.text ?? current.text;
  const providerMetadata = event.providerMetadata ?? current.providerMetadata;
  return {
    ...replaceContent(state, current.contentIndex, textContent(text, providerMetadata)),
    textParts: { ...state.textParts, [event.id]: { ...current, text, providerMetadata } }
  };
};
var ensureReasoning = (state, id, providerMetadata) => {
  if (state.reasoningParts[id])
    return state;
  return {
    ...appendContent(state, reasoningContent("", providerMetadata)),
    reasoningParts: {
      ...state.reasoningParts,
      [id]: { contentIndex: state.message.content.length, text: "", providerMetadata }
    }
  };
};
var reduceReasoningDelta = (state, event) => {
  const started = ensureReasoning(state, event.id, event.providerMetadata);
  const current = started.reasoningParts[event.id];
  if (!current)
    return started;
  const text = current.text + event.text;
  const providerMetadata = event.providerMetadata ?? current.providerMetadata;
  return {
    ...replaceContent(started, current.contentIndex, reasoningContent(text, providerMetadata)),
    reasoningParts: { ...started.reasoningParts, [event.id]: { ...current, text, providerMetadata } }
  };
};
var reduceReasoningEnd = (state, event) => {
  const current = state.reasoningParts[event.id];
  if (!current)
    return state;
  const text = event.text ?? current.text;
  const providerMetadata = event.providerMetadata ?? current.providerMetadata;
  return {
    ...replaceContent(state, current.contentIndex, reasoningContent(text, providerMetadata)),
    reasoningParts: { ...state.reasoningParts, [event.id]: { ...current, text, providerMetadata } }
  };
};
var reduceToolInputStart = (state, event) => ({
  ...state,
  toolInputs: {
    ...state.toolInputs,
    [event.id]: {
      name: event.name,
      namespace: event.namespace,
      text: "",
      providerMetadata: event.providerMetadata
    }
  }
});
var reduceToolInputDelta = (state, event) => {
  const current = state.toolInputs[event.id] ?? { name: event.name, namespace: event.namespace, text: "" };
  return {
    ...state,
    toolInputs: { ...state.toolInputs, [event.id]: { ...current, text: current.text + event.text } }
  };
};
var reduceToolInputEnd = (state, event) => {
  const current = state.toolInputs[event.id] ?? { name: event.name, namespace: event.namespace, text: "" };
  return {
    ...state,
    toolInputs: {
      ...state.toolInputs,
      [event.id]: {
        ...current,
        name: event.name,
        namespace: event.namespace,
        providerMetadata: event.providerMetadata ?? current.providerMetadata
      }
    }
  };
};
var toolCallContent = (event) => ToolCallPart.make({
  id: event.id,
  name: event.name,
  namespace: event.namespace,
  input: event.input,
  ...event.providerExecuted === undefined ? {} : { providerExecuted: event.providerExecuted },
  ...event.providerMetadata === undefined ? {} : { providerMetadata: event.providerMetadata }
});
var toolResultContent = (event) => ToolResultPart.make({
  id: event.id,
  name: event.name,
  namespace: event.namespace,
  result: event.result,
  ...event.providerExecuted === undefined ? {} : { providerExecuted: event.providerExecuted },
  ...event.providerMetadata === undefined ? {} : { providerMetadata: event.providerMetadata }
});
var reduceToolCall = (state, event) => {
  const { [event.id]: _finished, ...toolInputs } = state.toolInputs;
  return { ...appendContent(state, toolCallContent(event)), toolInputs };
};
var reduceResponseState = (state, event) => {
  const next = appendEvent(state, event);
  switch (event.type) {
    case "compaction":
      return appendContent(next, event);
    case "text-start":
      return ensureText(next, event.id, event.providerMetadata);
    case "text-delta":
      return reduceTextDelta(next, event);
    case "text-end":
      return reduceTextEnd(next, event);
    case "reasoning-start":
      return ensureReasoning(next, event.id, event.providerMetadata);
    case "reasoning-delta":
      return reduceReasoningDelta(next, event);
    case "reasoning-end":
      return reduceReasoningEnd(next, event);
    case "tool-input-start":
      return reduceToolInputStart(next, event);
    case "tool-input-delta":
      return reduceToolInputDelta(next, event);
    case "tool-input-end":
      return reduceToolInputEnd(next, event);
    case "tool-input-error": {
      const { [event.id]: _finished, ...toolInputs } = next.toolInputs;
      return { ...next, toolInputs };
    }
    case "tool-call":
      return reduceToolCall(next, event);
    case "tool-result":
      return appendContent(next, toolResultContent(event));
    case "media":
      return appendContent(next, event.providerMetadata === undefined ? { type: "media", media: event.media } : { type: "media", media: event.media, providerMetadata: event.providerMetadata });
    default:
      return next;
  }
};

class LLMResponse extends Class4("LLM.Response")({
  message: Message,
  events: ArraySchema(LLMEvent),
  usage: optional2(Usage),
  finishReason: FinishReasonDetails
}) {
  get text() {
    return responseText(this.events);
  }
  get reasoning() {
    return responseReasoning(this.events);
  }
  get toolCalls() {
    return this.events.filter(LLMEvent.is.toolCall);
  }
}
((LLMResponse2) => {
  LLMResponse2.empty = emptyResponseState;
  LLMResponse2.reduce = reduceResponseState;
  LLMResponse2.complete = (state) => state.finishReason === undefined ? undefined : new LLMResponse({
    message: state.message,
    events: [...state.events],
    usage: state.usage,
    finishReason: state.finishReason
  });
  LLMResponse2.fromEvents = (events) => LLMResponse2.complete(events.reduce(LLMResponse2.reduce, LLMResponse2.empty()));
  LLMResponse2.text = (response) => responseText(response.events);
  LLMResponse2.usage = (response) => response.usage ?? responseUsage(response.events);
  LLMResponse2.toolCalls = (response) => response.events.filter(LLMEvent.is.toolCall);
  LLMResponse2.reasoning = (response) => responseReasoning(response.events);
})(LLMResponse ||= {});
// core/packages/ai/src/provider-error.ts
var patterns = [
  /prompt is too long/i,
  /input is too long for requested model/i,
  /exceeded this model context window limit/i,
  /exceeds the context window/i,
  /exceeds (?:the )?(?:model'?s )?maximum context length(?: of [\d,]+ tokens?|\s*\([\d,]+\))/i,
  /input token count.*exceeds the maximum/i,
  /number of input tokens exceeds maximum length/i,
  /tokens in request more than max tokens allowed/i,
  /maximum prompt length is \d+/i,
  /reduce the length of the messages/i,
  /requested input length \d+ exceeds maximum input length/i,
  /maximum context length is \d+ tokens/i,
  /exceeds (?:the )?maximum allowed input length of [\d,]+ tokens?/i,
  /input(?: \(\d+ tokens\))? is longer than the model'?s context length/i,
  /exceeds the limit of \d+/i,
  /exceeds the available context size/i,
  /greater than the context length/i,
  /`inputs` tokens \+ `max_new_tokens` must be <= \d+/i,
  /context window exceeds limit/i,
  /exceeded model token limit/i,
  /context[_ ]length[_ ]exceeded/i,
  /context length is only \d+ tokens/i,
  /input length.*exceeds.*context length/i,
  /prompt (?:too long|\u8D85\u957F)/i,
  /too large for model with \d+ maximum context length/i,
  /prompt has [\d,]+ tokens?, but the configured context size is [\d,]+ tokens?/i,
  /model_context_window_exceeded/i,
  /range of input length should be/i,
  /too many tokens/i,
  /token limit exceeded/i,
  /request_too_large/i
];
var payloadPatterns = [/request entity too large/i, /payload too large/i, /request too large/i];
var exclusions = [/^(throttling error|service unavailable):/i, /rate limit/i, /too many requests/i];
var isContextOverflow = (message) => !exclusions.some((pattern) => pattern.test(message)) && (patterns.some((pattern) => pattern.test(message)) || /^4(?:00|13)\s*(status code)?\s*\(no body\)/i.test(message));
var isPayloadTooLarge = (message) => payloadPatterns.some((pattern) => pattern.test(message));
var isRetryable = (error) => {
  const override = error.reason.http?.headers["x-should-retry"];
  if (override === "true")
    return true;
  if (override === "false")
    return false;
  switch (error.reason._tag) {
    case "RateLimit":
    case "ProviderInternal":
      return true;
    case "Transport":
      return error.reason.delivery !== "rejected" && (error.reason.delivery !== "accepted" || error.reason.operation === "read");
    case "InvalidProviderOutput":
      return error.reason.classification === "incomplete-stream";
    case "UnknownProvider":
      return true;
    case "Authentication":
    case "QuotaExceeded":
    case "ContentPolicy":
    case "InvalidRequest":
    case "UnsupportedOperation":
    case "NoRoute":
    case "Timeout":
      return false;
    default: {
      const exhaustive = error.reason;
      return exhaustive;
    }
  }
};
var decodeJson = decodeUnknownOption2(fromJsonString2(Unknown2));
var QUOTA_CODES = new Set([
  "insufficient_quota",
  "usage_not_included",
  "billing_error",
  "gousagelimiterror",
  "freeusagelimiterror",
  "creditlimitexceeded"
]);
var AUTH_CODES = new Set(["authentication_error", "permission_error", "permission_denied", "api_key_invalid"]);
var SERVER_CODES = new Set([
  "api_error",
  "internal_error",
  "internalserverexception",
  "modelstreamerrorexception",
  "overloaded_error",
  "server_error",
  "server_is_overloaded",
  "slow_down",
  "serviceunavailableexception"
]);
var INVALID_REQUEST_CODES = new Set([
  "model_not_found",
  "invalid_prompt",
  "invalid_request",
  "invalid_request_error",
  "validationexception"
]);
var CONTENT_POLICY_CODES = new Set([
  "content_filter",
  "content_moderation",
  "responsibleaipolicyviolation",
  "content_policy_violation",
  "image_content_policy_violation",
  "refusal"
]);
var GATEWAY_CODE_LABEL = /^[^:\n]+: \[([A-Za-z0-9_.-]+)\]/;
var AUTH_TEXT = /incorrect api key provided/i;
var RATE_LIMIT_TEXT = /rate increased too quickly|rate[-_\s]?limit|too[_\s]?many[_\s]?requests/i;
var QUOTA_TEXT = /insufficient[-_\s]?(?:quota|balance)|quota[-_\s]?exceeded|budget exceeded|usage limit|limit exhausted|package has expired|plan does not yet include/i;
var CONTENT_POLICY_TEXT = /violating our usage policy|blocked by content filtering policy|content[-_\s]?policy|rejected as a result of our safety system|detected potentially unsafe or sensitive content/i;
var SERVER_ERROR_TEXT = /\b(?:try again|(?:please |you can )?retry (?:the |this |your )?request|try (?:the |this |your )?request again|(?:currently |temporarily )?at capacity|overloaded|temporarily unavailable|service[-_\s]?unavailable|(?:server|internal)[-_\s]?error|server (?:is )?busy|provider returned (?:an )?error|resource[-_\s]?exhausted|upstream (?:connect|connection|request)|request buffer limit while retrying upstream)\b/i;
var Message2 = String4.check(isPattern2(/\S/));
var messageAt = (fields, message) => Struct(fields).pipe(decodeTo2(String4, {
  decode: transform(message),
  encode: forbidden(() => "Provider error messages are decode-only")
}));
var decodeMessage = decodeUnknownOption2(fromJsonString2(Union2([
  messageAt({ error: Struct({ message: Message2 }) }, (body) => body.error.message),
  messageAt({ error: Message2 }, (body) => body.error),
  messageAt({ message: Message2 }, (body) => body.message),
  messageAt({ Message: Message2 }, (body) => body.Message),
  messageAt({ detail: Message2 }, (body) => body.detail),
  messageAt({ errors: NonEmptyArray(Struct({ message: Message2 })) }, (body) => body.errors[0].message)
])));
var providerErrorMessage = (body) => getOrUndefined(decodeMessage(body));
function classifyProviderFailure(input) {
  const details = { message: input.message, body: input.rawBody, http: input.http, cause: input.cause };
  const body = input.rawBody ?? "";
  const codes = [
    ...providerCodes(input.data),
    ...providerCodes(body),
    ...providerCodes(input.message),
    ...GATEWAY_CODE_LABEL.exec(input.message)?.slice(1) ?? []
  ].map((code) => code.toLowerCase());
  const text = [input.message, body].filter((value) => value.length > 0).join(`
`);
  const clientScoped = input.status === undefined || input.status >= 400 && input.status < 500;
  if (clientScoped && (codes.includes("context_length_exceeded") || codes.includes("model_context_window_exceeded") || codes.includes("request_too_large") || isContextOverflow(text)))
    return new InvalidRequestError({ ...details, classification: "context-overflow" });
  if (input.status === 413 || isPayloadTooLarge(text))
    return new InvalidRequestError({ ...details, classification: "payload-too-large" });
  if (codes.some((code) => CONTENT_POLICY_CODES.has(code)) || clientScoped && CONTENT_POLICY_TEXT.test(input.message))
    return new ContentPolicyError(details);
  if (input.status === 402 || codes.some((code) => QUOTA_CODES.has(code)) || input.status === 429 && QUOTA_TEXT.test(text))
    return new QuotaExceededError(details);
  if (input.status === 401 || input.status === 403 || codes.some((code) => AUTH_CODES.has(code)) || input.status === 400 && AUTH_TEXT.test(text))
    return new AuthenticationError(details);
  if (input.status === 429 || codes.some((code) => code.includes("rate_limit") || code === "too_many_requests" || code === "throttlingexception") || RATE_LIMIT_TEXT.test(text))
    return new RateLimitError({
      ...details,
      retryAfterMs: input.retryAfterMs,
      rateLimit: input.rateLimit
    });
  if (input.status === 408 || input.status === 409 || input.status !== undefined && input.status >= 500 || (input.status === undefined || input.status < 400) && (!codes.some((code) => INVALID_REQUEST_CODES.has(code)) && SERVER_ERROR_TEXT.test(text) || codes.some((code) => SERVER_CODES.has(code) || code.includes("exhausted") || code.includes("unavailable"))))
    return new ProviderInternalError({
      ...details,
      retryAfterMs: input.retryAfterMs
    });
  if (codes.some((code) => INVALID_REQUEST_CODES.has(code)))
    return new InvalidRequestError(details);
  if (input.status !== undefined && input.status >= 400 && input.status < 500)
    return new InvalidRequestError(details);
  return new UnknownProviderError(details);
}
function providerCodes(value) {
  const decoded = typeof value === "string" ? getOrUndefined(decodeJson(value)) : value;
  if (!isRecord2(decoded))
    return [];
  const error = isRecord2(decoded.error) ? decoded.error : undefined;
  const inner = error && isRecord2(error.innererror) ? error.innererror : undefined;
  const metadata = error && isRecord2(error.metadata) ? error.metadata : undefined;
  const response = isRecord2(decoded.response) ? decoded.response : undefined;
  const responseError = response && isRecord2(response.error) ? response.error : undefined;
  const exception = isRecord2(decoded.exception) ? decoded.exception : undefined;
  return [
    decoded.code,
    Array.isArray(decoded.errors) ? decoded.name : undefined,
    decoded.error_type,
    error?.code,
    error?.type,
    error?.status,
    error?.error_type,
    ...Array.isArray(error?.details) ? error.details.map((detail) => isRecord2(detail) ? detail.reason : undefined) : [],
    inner?.code,
    metadata?.error_type,
    responseError?.code,
    response?.error_type,
    exception?.type
  ].filter((value) => typeof value === "string");
}
function isRecord2(value) {
  return typeof value === "object" && value !== null;
}

// core/packages/ai/src/route/executor.ts
var headerDetails = (headers) => Object.fromEntries(Object.entries(headers).map(([name, value]) => [name, String(value)]));
var normalizedHeaders = (headers) => Object.fromEntries(Object.entries(headers).map(([key, value]) => [key.toLowerCase(), value]));
var retryAfterMs = (headers) => {
  const millis = Number(headers["retry-after-ms"]);
  if (Number.isFinite(millis))
    return Math.max(0, millis);
  const value = headers["retry-after"];
  if (!value)
    return;
  const seconds = Number(value);
  if (Number.isFinite(seconds))
    return Math.max(0, seconds * 1000);
  const date = Date.parse(value);
  if (!Number.isNaN(date))
    return Math.max(0, date - Date.now());
  return;
};
var addRateLimitValue = (target, key, value) => {
  if (key.length > 0)
    target[key] = value;
};
var rateLimitDetails = (headers, retryAfter) => {
  const limit = {};
  const remaining = {};
  const reset = {};
  Object.entries(headers).forEach(([name, value]) => {
    const openaiLimit = /^x-ratelimit-limit-(.+)$/.exec(name)?.[1];
    if (openaiLimit)
      return addRateLimitValue(limit, openaiLimit, value);
    const openaiRemaining = /^x-ratelimit-remaining-(.+)$/.exec(name)?.[1];
    if (openaiRemaining)
      return addRateLimitValue(remaining, openaiRemaining, value);
    const openaiReset = /^x-ratelimit-reset-(.+)$/.exec(name)?.[1];
    if (openaiReset)
      return addRateLimitValue(reset, openaiReset, value);
    const anthropic = /^anthropic-ratelimit-(.+)-(limit|remaining|reset)$/.exec(name);
    if (!anthropic)
      return;
    if (anthropic[2] === "limit")
      return addRateLimitValue(limit, anthropic[1], value);
    if (anthropic[2] === "remaining")
      return addRateLimitValue(remaining, anthropic[1], value);
    return addRateLimitValue(reset, anthropic[1], value);
  });
  if (retryAfter === undefined && Object.keys(limit).length === 0 && Object.keys(remaining).length === 0 && Object.keys(reset).length === 0)
    return;
  return new HttpRateLimitDetails({
    retryAfterMs: retryAfter,
    limit: Object.keys(limit).length === 0 ? undefined : limit,
    remaining: Object.keys(remaining).length === 0 ? undefined : remaining,
    reset: Object.keys(reset).length === 0 ? undefined : reset
  });
};
var responseHttp = (response) => new HttpContext({
  url: response.request.url,
  status: response.status,
  headers: headerDetails(response.headers)
});
var MAX_BODY_CHARS = 2000;
var providerMessage = (status, body) => {
  const fallback = `Provider request failed with HTTP ${status}`;
  const text = body?.trim() ?? "";
  const message = providerErrorMessage(text);
  if (message)
    return message;
  if (!text || /^<(?:!doctype|html)/i.test(text))
    return fallback;
  return `${fallback}: ${text.length > MAX_BODY_CHARS ? `${text.slice(0, MAX_BODY_CHARS)}\u2026` : text}`;
};
var statusError = (response) => gen2(function* () {
  if (response.status < 400)
    return response;
  const result = yield* response.text.pipe(result2);
  return yield* httpFailure({
    message: providerMessage(response.status, result._tag === "Success" ? result.success : undefined),
    url: response.request.url,
    status: response.status,
    responseHeaders: headerDetails(response.headers),
    responseBody: result._tag === "Success" ? result.success : undefined,
    cause: result._tag === "Failure" ? result.failure.cause ?? result.failure : undefined
  });
});
var httpFailure = (input) => {
  const headers = normalizedHeaders(fromInput(input.responseHeaders));
  const retryAfter = retryAfterMs(headers);
  const rateLimit = rateLimitDetails(headers, retryAfter);
  return new AIError({
    reason: classifyProviderFailure({
      message: input.message,
      status: input.status,
      data: input.data,
      rawBody: input.responseBody,
      retryAfterMs: retryAfter,
      rateLimit,
      cause: input.cause,
      http: input.status === undefined || input.url === undefined ? undefined : new HttpContext({ url: input.url, status: input.status, headers })
    })
  });
};
var NativeTransportFailure = Struct({
  message: String4,
  code: optionalKey2(String4),
  cause: optionalKey2(Unknown2)
});
var decodeNativeTransportFailure = decodeUnknownOption2(NativeTransportFailure);
var nativeTransportFailure = (error) => {
  const failure = getOrUndefined(decodeNativeTransportFailure(error));
  if (!failure)
    return;
  if (failure.code !== undefined)
    return failure;
  const cause = getOrUndefined(decodeNativeTransportFailure(failure.cause));
  if (cause?.code !== undefined)
    return cause;
  return failure;
};
var rootCause = (error) => isHttpClientError(error) && ("cause" in error.reason) && error.reason.cause !== undefined ? rootCause(error.reason.cause) : error;
var CONNECTION_LOST = "Connection lost while reading the response";
var httpError = (input) => {
  const request = isHttpClientError(input.error) ? input.error.request : input.request;
  const transportError = (failure) => new AIError({
    reason: new TransportError({
      message: failure.message,
      cause: source,
      http: input.http,
      transport: "http",
      operation: input.operation,
      code: failure.code,
      url: request.url
    })
  });
  const source = rootCause(input.error);
  const native = nativeTransportFailure(source);
  const code = native?.code;
  const detail = code && native?.message && !native.message.includes(code) ? `${code}: ${native.message}` : native?.message;
  const message = detail ?? (input.error instanceof Error ? input.error.message : undefined);
  if (isTimeoutError2(input.error) || isTimeoutError2(source))
    return transportError({ message: message ?? "HTTP transport timed out", code: code ?? "Timeout" });
  if (!isHttpClientError(input.error))
    return transportError({ message: message ?? "HTTP transport failed", code });
  if (input.operation === "read" && input.error.reason._tag === "DecodeError")
    return transportError({ message: detail ? `${CONNECTION_LOST}: ${detail}` : CONNECTION_LOST, code });
  if (input.error.reason._tag === "TransportError") {
    return transportError({
      message: message ?? input.error.reason.description ?? "HTTP transport failed",
      code: code ?? input.error.reason._tag
    });
  }
  return transportError({
    message: message ?? `HTTP transport failed: ${input.error.reason._tag}`,
    code: code ?? input.error.reason._tag
  });
};
var responseStream = (response) => response.stream.pipe(mapError4((error) => httpError({ error, request: response.request, operation: "read", http: responseHttp(response) })));
var layer2 = effect(Service2, gen2(function* () {
  const http = yield* HttpClient;
  const executeOnce = (request, middleware) => gen2(function* () {
    if (!middleware)
      return yield* http.execute(request).pipe(mapError2((error) => httpError({ error, request, operation: "request" })), flatMap2(statusError));
    const response = yield* middleware(request, (input) => http.execute(input).pipe(mapError2((cause) => cause instanceof Error ? cause : new Error(String(cause))))).pipe(mapError2((error) => httpError({ error, request, operation: "request" })));
    return yield* statusError(response);
  });
  return Service2.of({
    execute: executeOnce
  });
}));
var fetchLayer = layer2.pipe(provide2(layer));

// core/packages/ai/src/media-client.ts
var make21 = (service, input) => ({
  layer: effect(service, gen2(function* () {
    const executor = yield* Service2;
    const notQueued = (route, operation) => new AIError({
      reason: new UnsupportedOperationError({
        operation: `${input.modality}.${operation}`,
        provider: route.provider,
        route: route.id,
        message: `${route.provider}/${route.id} is not a queued route; use generate or stream`
      })
    });
    const start = (request) => {
      const route = request.model.route;
      if (route.kind !== "queued")
        return fail6(notQueued(route, "start"));
      return route.start(request, executor.execute);
    };
    return service.of({
      start,
      resume: (model, token) => {
        if (model.route.kind !== "queued")
          return fail6(notQueued(model.route, "resume"));
        return model.route.resume(model, token, executor.execute);
      },
      generate: (request, options) => {
        const route = request.model.route;
        if (route.kind !== "queued")
          return route.generate(request, executor.execute);
        return start(request).pipe(flatMap2((generation) => generation.await(options)));
      },
      stream: (request, options) => {
        const route = request.model.route;
        if (route.kind === "stream")
          return route.stream(request, executor.execute);
        if (route.kind === "queued")
          return unwrap2(start(request).pipe(map7((generation) => resultEvents(generation, input.responseEvents, options))));
        return fromIterableEffect(map7(route.generate(request, executor.execute), input.responseEvents));
      }
    });
  })),
  generate: (request, options) => service.use((client) => client.generate(request, options)),
  stream: (request, options) => unwrap2(service.useSync((client) => client.stream(request, options))),
  start: (request) => service.use((client) => client.start(request)),
  resume: (model, token) => service.use((client) => client.resume(model, token))
});

// core/packages/ai/src/route/endpoint.ts
var path2 = (value, options = {}) => ({
  ...options,
  path: value
});
var trimBaseUrl = (value) => value.replace(/\/+$/, "");
var renderPart = (part, input) => typeof part === "function" ? part(input) : part;
var render = (endpoint, input) => {
  const url = new URL(`${trimBaseUrl(endpoint.baseURL ?? "")}${renderPart(endpoint.path, input)}`);
  for (const [key, value] of Object.entries(endpoint.query ?? {}))
    url.searchParams.set(key, value);
  return url;
};

// core/packages/ai/src/route/auth.ts
class MissingCredentialError extends Error {
  source;
  _tag = "MissingCredentialError";
  constructor(source, message = `Missing auth credential: ${source}`) {
    super(message);
    this.source = source;
  }
}
var auth = (apply) => {
  const self = {
    apply,
    andThen: (that) => auth((input) => apply(input).pipe(flatMap2((headers) => that.apply({ ...input, headers })))),
    orElse: (that) => auth((input) => apply(input).pipe(catch_2(() => that.apply(input)))),
    pipe: (f) => f(self)
  };
  return self;
};
var none3 = auth((input) => succeed5(input.headers));
var toAIError = (error) => {
  if (error instanceof AIError)
    return error;
  const message = error instanceof MissingCredentialError ? error.message : `Failed to resolve auth config: ${error.message}`;
  return new AIError({ reason: new AuthenticationError({ message, cause: error }) });
};
var toEffect = (input) => (authInput) => input.apply(authInput).pipe(mapError2(toAIError));

// core/packages/ai/src/utils/json.ts
var Json3 = fromJsonString2(Unknown2);
var decodeJson2 = decodeUnknownSync(Json3);
var encodeJson = encodeSync2(Json3);

// core/packages/ai/src/utils/sanitize.ts
var sanitizeSurrogates = (value) => {
  if (typeof value === "string")
    return value.toWellFormed();
  if (Array.isArray(value))
    return value.map(sanitizeSurrogates);
  if (value instanceof Uint8Array || value instanceof Error || value instanceof Asset)
    return value;
  if (isRecord(value))
    return Object.fromEntries(Object.entries(value).map(([key, entry]) => [key.toWellFormed(), sanitizeSurrogates(entry)]));
  return value;
};
// core/packages/ai/src/route/media.ts
var inline = (input) => {
  const transport = makeTransport(input);
  return {
    kind: "inline",
    id: input.protocol.id,
    provider: input.protocol.provider,
    protocol: input.protocol.id,
    generate: fn2(`MediaRoute.generate`)(function* (request, execute) {
      const submitted = yield* transport.submit(request, { unsupported: input.protocol.unsupported, from: input.protocol.body.from }, execute);
      return yield* input.protocol.response.decode(submitted.response, submitted.context);
    })
  };
};
var READ_RETRY_MAX_DELAY = seconds(30);
var READ_RETRY = max3([
  min3([exponential("1 second"), spaced(READ_RETRY_MAX_DELAY)]),
  recurs(8)
]).pipe(jittered, setInputType(), modifyDelay(({ input, duration }) => succeed5(min2(input.reason._tag === "RateLimit" || input.reason._tag === "ProviderInternal" ? max2(duration, millis(input.reason.retryAfterMs ?? 0)) : duration, READ_RETRY_MAX_DELAY))));
var queued = (input) => {
  const transport = makeTransport(input);
  const protocol = input.protocol;
  const decodeToken = decodeUnknownEffect2(protocol.token);
  const encodeToken = encodeSync2(protocol.token);
  const generationRoute = (token, http, execute) => {
    const materialize = (asset) => asset.materialize().pipe(provideService2(RequestExecutorService, { execute }));
    const poll = (operation) => transport.call("GET", operation.path(token), http, execute).pipe(retry2({ schedule: READ_RETRY, while: isRetryable }), flatMap2((sent) => operation.decode(sent.response, { token, auth: sent.auth, materialize })));
    const status = poll(protocol.status);
    const cancel = protocol.cancel;
    const send = cancel === undefined ? undefined : transport.call(cancel.method, cancel.path(token), http, execute).pipe(asVoid2);
    return {
      status,
      result: poll(protocol.result),
      cancel: send !== undefined && cancel?.activeOnly ? status.pipe(flatMap2((snapshot) => isTerminal(snapshot.status) ? void_3 : send)) : send
    };
  };
  const start = fn2("MediaRoute.start")(function* (request, execute) {
    const submitted = yield* transport.submit(request, { unsupported: protocol.unsupported, prepare: protocol.start.prepare, from: protocol.start.body.from }, execute);
    const started = yield* protocol.start.decode(submitted.response, submitted.context);
    const route = generationRoute(started.token, submitted.context.request.http, execute);
    return new Generation(route, encodeToken(started.token), started.snapshot);
  });
  const resume = fn2("MediaRoute.resume")(function* (model, raw, execute) {
    const token = yield* decodeToken(raw).pipe(mapError2((cause) => new AIError({
      reason: new InvalidRequestError({
        message: `${protocol.id} cannot resume a generation from this token`,
        cause
      })
    })));
    const route = generationRoute(token, transport.http(model), execute);
    return new Generation(route, encodeToken(token), yield* route.status);
  });
  return { kind: "queued", id: protocol.id, provider: protocol.provider, protocol: protocol.id, start, resume };
};
var stream2 = (input) => {
  const transport = makeTransport(input);
  const protocol = input.protocol;
  const events = (request, execute, mode) => unwrap2(gen2(function* () {
    const submitted = yield* transport.submit({ ...request, mode }, { unsupported: protocol.unsupported, from: protocol.body.from }, execute);
    const http = responseHttp(submitted.response);
    return suspend4(() => {
      let state = protocol.initial();
      return protocol.frames(responseStream(submitted.response), submitted.context).pipe(mapEffect2((frame) => protocol.step(state, frame).pipe(map7(([next, output]) => {
        state = next;
        return output;
      }))), flattenIterable, concat(suspend4(() => fromIterableEffect(protocol.finish(state, { ...submitted.context, http })))), mapError4((error) => error.reason.http !== undefined ? error : new AIError({
        reason: AIErrorReason.make({
          ...error.reason,
          message: error.reason.message,
          cause: error.reason.cause,
          http
        })
      })));
    });
  }));
  return {
    kind: "stream",
    id: protocol.id,
    provider: protocol.provider,
    protocol: protocol.id,
    stream: (request, execute) => events(request, execute, "stream"),
    generate: (request, execute) => events(request, execute, "generate").pipe(runCollect, flatMap2(input.collect))
  };
};
var makeTransport = (input) => {
  const routeHttp = input.headers === undefined ? undefined : new HttpOptions({ headers: input.headers });
  const authorize = toEffect(input.auth);
  const baseURL = (path) => new URL(`${trimBaseUrl(input.endpoint.baseURL ?? "")}${path}`);
  const send = fn2("MediaRoute.send")(function* (call, execute) {
    const encoded = encode(call.body, call.headers);
    const url = call.url.toString();
    const headers = yield* authorize({
      request: call.request,
      method: call.method,
      url,
      body: encoded.text,
      headers: encoded.headers
    });
    const response = yield* execute(encoded.apply(make19(call.method)(url).pipe(setHeaders(headers))));
    return {
      response,
      auth: Object.fromEntries(Object.entries(headers).filter(([key, value]) => encoded.headers[key] !== value))
    };
  });
  return {
    http: (model) => mergeHttpOptions(routeHttp, model.http),
    submit: fn2("MediaRoute.submit")(function* (request, protocol, execute) {
      yield* rejectUnsupported(input.protocol.id, input.protocol.provider, request, protocol.unsupported);
      const http = mergeHttpOptions(routeHttp, request.model.http, request.http);
      const headers = fromInput(http?.headers);
      const prepared = protocol.prepare === undefined ? request : yield* protocol.prepare(request, (path, body) => send({ method: "POST", url: baseURL(path), headers, request, body }, execute).pipe(map7((sent) => sent.response)));
      const resolved = { ...sanitizeSurrogates({ ...prepared, http }), model: request.model };
      const body = yield* protocol.from(resolved);
      const url = withQuery(withQuery(render(input.endpoint, { request: resolved, body }), body.type === "multipart" ? undefined : body.query), http?.query);
      const sent = yield* send({ method: "POST", url, headers, request: resolved, body }, execute);
      return { response: sent.response, context: { request: resolved, body } };
    }),
    call: (method, path, http, execute) => {
      const url = withQuery(/^https?:\/\//.test(path) ? new URL(path) : baseURL(path), http?.query);
      for (const [key, value] of Object.entries(input.endpoint.query ?? {}))
        url.searchParams.set(key, value);
      return send({ method, url, headers: fromInput(http?.headers), request: { http } }, execute);
    }
  };
};
var withQuery = (url, query) => {
  for (const [key, value] of Object.entries(query ?? {})) {
    url.searchParams.delete(key);
    for (const item of typeof value === "string" ? [value] : value)
      url.searchParams.append(key, item);
  }
  return url;
};
var encode = (body, headers) => {
  if (body === undefined)
    return { text: "", headers, apply: (request) => request };
  if (body.type === "json") {
    const text = encodeJson(body.value);
    return { text, headers, apply: bodyText(text, "application/json") };
  }
  if (body.type === "binary")
    return {
      text: `[${body.contentType}]`,
      headers,
      apply: bodyUint8Array(body.value, body.contentType)
    };
  return {
    text: "[multipart/form-data]",
    headers: remove(headers, "content-type"),
    apply: bodyFormData(body.value)
  };
};
var rejectUnsupported = (route, provider, request, unsupported) => {
  const present = (unsupported ?? []).filter((field) => {
    const value = request[field];
    return Array.isArray(value) ? value.length > 0 : value !== undefined;
  });
  if (present.length === 0)
    return void_3;
  return fail6(new AIError({
    reason: new UnsupportedOperationError({
      operation: `media.${present[0]}`,
      provider,
      route,
      message: `${provider}/${route} does not support ${present.join(", ")}`
    })
  }));
};

// core/packages/ai/src/media-model.ts
class MediaModel {
  id;
  provider;
  route;
  http;
  constructor(input) {
    this.id = ModelID.make(input.id);
    this.provider = ProviderID.make(input.provider);
    this.route = input.route;
    this.http = input.http;
  }
}
var composeRoute = (route, input, collect) => {
  if (isStreamInput(route))
    return stream2({ ...composition(route, input), collect });
  if (isQueuedInput(route))
    return queued(composition(route, input));
  return inline(composition(route, input));
};
var composition = (route, input) => ({
  protocol: route.protocol,
  endpoint: path2(route.path, { baseURL: input.baseURL ?? route.baseURL }),
  auth: input.auth,
  headers: route.headers === undefined && input.headers === undefined ? undefined : { ...route.headers, ...input.headers }
});
var isStreamInput = (route) => route.protocol.kind === "stream";
var isQueuedInput = (route) => route.protocol.kind === "queued";

// core/packages/ai/src/image.ts
class ImageModel extends MediaModel {
  static fromRoute(route, input) {
    return new ImageModel({
      id: input.id,
      provider: route.protocol.provider,
      http: input.http,
      route: composeRoute(route, input, collectResponse)
    });
  }
}
var ImageModelSchema = declare((value) => value instanceof ImageModel, {
  expected: "Image.Model"
});
var ImageSize = declare((value) => typeof value === "string" && /^\d+x\d+$/.test(value), { title: "ImageSize" });
var ImageAspectRatio = AspectRatio;

class ImageRequest extends Class4("Image.Request")({
  model: ImageModelSchema,
  prompt: String4,
  images: optional2(ArraySchema(AssetSchema)),
  mask: optional2(AssetSchema),
  n: optional2(Int),
  size: optional2(ImageSize),
  aspectRatio: optional2(ImageAspectRatio),
  seed: optional2(Number5),
  format: optional2(String4),
  providerOptions: optional2(Record(String4, Unknown2)),
  http: optional2(HttpOptions)
}) {
}

class ImageResponse extends Class4("Image.Response")({
  images: ArraySchema(AssetSchema),
  usage: optional2(MediaUsage),
  notices: optional2(ArraySchema(Notice)),
  providerMetadata: optional2(ProviderMetadata)
}) {
  get image() {
    return this.images[0];
  }
}
var ImagePartialEvent = Struct({
  type: tag("image-partial"),
  index: Number5,
  image: AssetSchema
}).annotate({ identifier: "Image.Event.Partial" });
var ImageOutputEvent = Struct({
  type: tag("image"),
  index: Number5,
  image: AssetSchema
}).annotate({ identifier: "Image.Event.Image" });
var ImageFinishEvent = Struct({
  type: tag("finish"),
  usage: optional2(MediaUsage),
  notices: optional2(ArraySchema(Notice)),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "Image.Event.Finish" });
var imageEventTagged = Union2([
  QueuedEvent,
  ProgressEvent,
  ImagePartialEvent,
  ImageOutputEvent,
  ImageFinishEvent
]).pipe(toTaggedUnion("type"));
var ImageEvent = Object.assign(imageEventTagged, {
  is: {
    generationQueued: imageEventTagged.guards["generation-queued"],
    generationProgress: imageEventTagged.guards["generation-progress"],
    imagePartial: imageEventTagged.guards["image-partial"],
    image: imageEventTagged.guards.image,
    finish: imageEventTagged.guards.finish
  }
});
var collectResponse = (events) => {
  const finish = events.find(ImageEvent.is.finish);
  if (finish === undefined)
    return die2(new Error("The image stream completed without a finish event"));
  return succeed5(new ImageResponse({
    images: events.filter(ImageEvent.is.image).map((event) => event.image),
    usage: finish.usage,
    notices: finish.notices,
    providerMetadata: finish.providerMetadata
  }));
};

// core/packages/ai/src/image-client.ts
class ImageClientService extends Service()("@opencode/ImageClient") {
}
var Service4 = ImageClientService;
var ImageClient = {
  Service: Service4,
  ...make21(Service4, {
    modality: "image",
    responseEvents: (response) => [
      ...response.images.map((image, index) => ImageOutputEvent.make({ index, image })),
      ImageFinishEvent.make({
        usage: response.usage,
        notices: response.notices,
        providerMetadata: response.providerMetadata
      })
    ]
  })
};
// core/packages/ai/src/protocols/shared.ts
var isJson2 = is2(Json2);
var JsonObject = Record(String4, Unknown2);
var joinText = (parts) => parts.map((part) => part.text).join(`
`);
var escapeSystemUpdateText = (text) => text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
var wrapSystemUpdate = (parts) => `<system-update>
${escapeSystemUpdateText(joinText(parts))}
</system-update>`;
var systemUpdateText = fn2("ProviderShared.systemUpdateText")(function* (route, message) {
  const content = [];
  for (const part of message.content) {
    if (!supportsContent(part, ["text"]))
      return yield* unsupportedContent(route, "system", ["text"]);
    content.push(part);
  }
  return content;
});
var wrappedSystemUpdate = fn2("ProviderShared.wrappedSystemUpdate")(function* (route, message) {
  const content = yield* systemUpdateText(route, message);
  return { type: "text", text: wrapSystemUpdate(content), cache: content.at(-1)?.cache };
});
var invalidRequest = (message, cause) => new AIError({
  reason: new InvalidRequestError({ message, cause })
});
var unsupportedOperation = (input) => new AIError({
  reason: new UnsupportedOperationError({
    operation: input.operation,
    message: input.message,
    provider: input.provider,
    route: input.route,
    cause: input.cause
  })
});
var formatContentTypes = (types) => {
  if (types.length <= 1)
    return types[0] ?? "";
  if (types.length === 2)
    return `${types[0]} and ${types[1]}`;
  return `${types.slice(0, -1).join(", ")}, and ${types.at(-1)}`;
};
var supportsContent = (part, types) => types.includes(part.type);
var unsupportedContent = (route, role, types) => invalidRequest(`${route} ${role} messages only support ${formatContentTypes(types)} content for now`);
var validateWith = (decode) => (payload) => decode(payload).pipe(mapError2((error) => invalidRequest(error.message, error)));
// ../../../../../opencode-canonical/core/node_modules/.bun/effect@4.0.0-rc.112/node_modules/effect/dist/unstable/socket/Socket.js
class WebSocketConstructor extends (/* @__PURE__ */ Service()("@effect/platform/Socket/WebSocketConstructor")) {
}
// core/packages/ai/src/route/transport/websocket.ts
var MAX_FRAME_BYTES = 16 * 1024 * 1024;
var transportError = (message, input) => new AIError({
  reason: new TransportError({
    message,
    body: input.body,
    cause: input.cause,
    transport: "websocket",
    operation: input.operation,
    url: input.url,
    code: input.code,
    phase: input.phase,
    delivery: input.delivery
  })
});
var annotateTransportError = (error, input) => error.reason._tag === "Transport" ? new AIError({
  reason: new TransportError({
    ...error.reason,
    message: error.reason.message,
    cause: error.reason.cause,
    phase: input.phase,
    delivery: input.delivery
  })
}) : error;
var eventMessage = (event) => {
  if ("message" in event && typeof event.message === "string")
    return event.message;
  return event.type;
};
var binaryMessage = (data) => {
  if (data instanceof Uint8Array)
    return data;
  if (data instanceof ArrayBuffer)
    return new Uint8Array(data);
  if (ArrayBuffer.isView(data))
    return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
  return;
};
var waitOpen = (ws, input) => {
  if (ws.readyState === globalThis.WebSocket.OPEN)
    return void_3;
  if (ws.readyState === globalThis.WebSocket.CLOSING || ws.readyState === globalThis.WebSocket.CLOSED) {
    return fail6(transportError(`WebSocket closed before opening (state ${ws.readyState})`, {
      url: input.url,
      operation: "request",
      code: "closed",
      phase: "connect",
      delivery: "not-sent"
    }));
  }
  return callback2((resume, signal) => {
    const cleanup = () => {
      ws.removeEventListener("open", onOpen);
      ws.removeEventListener("error", onError);
      ws.removeEventListener("close", onClose);
      signal.removeEventListener("abort", onAbort);
    };
    const onAbort = () => {
      cleanup();
      if (ws.readyState === globalThis.WebSocket.CLOSED || ws.readyState === globalThis.WebSocket.CLOSING)
        return;
      ws.addEventListener("error", () => {}, { once: true });
      ws.close(1000);
    };
    const onOpen = () => {
      cleanup();
      resume(void_3);
    };
    const onError = (event) => {
      cleanup();
      resume(fail6(transportError(`Failed to open WebSocket: ${eventMessage(event)}`, {
        cause: "error" in event ? event.error ?? event : event,
        url: input.url,
        operation: "request",
        phase: "connect",
        delivery: "not-sent"
      })));
    };
    const onClose = (event) => {
      cleanup();
      resume(fail6(transportError(`WebSocket closed before opening with code ${event.code}`, {
        body: event.reason,
        cause: event,
        url: input.url,
        operation: "request",
        code: String(event.code),
        phase: "connect",
        delivery: "not-sent"
      })));
    };
    ws.addEventListener("open", onOpen, { once: true });
    ws.addEventListener("error", onError, { once: true });
    ws.addEventListener("close", onClose, { once: true });
    signal.addEventListener("abort", onAbort, { once: true });
  });
};
var open = (input) => gen2(function* () {
  const constructor = yield* WebSocketConstructor;
  const ws = yield* try_3({
    try: () => constructor(input.url, {
      headers: input.headers
    }),
    catch: (error) => transportError(error instanceof Error ? error.message : "Failed to construct WebSocket", {
      cause: error,
      url: input.url,
      operation: "request",
      phase: "connect",
      delivery: "not-sent"
    })
  });
  return yield* fromWebSocket(ws, input);
});
var fromWebSocket = (ws, input) => gen2(function* () {
  yield* waitOpen(ws, input);
  const messages = yield* unbounded();
  const oversized = (message) => typeof message === "string" ? new Blob([message]).size > MAX_FRAME_BYTES : message.byteLength > MAX_FRAME_BYTES;
  const rejectOversized = (message) => {
    if (!oversized(message))
      return false;
    failCauseUnsafe(messages, fail4(transportError("WebSocket message exceeds the 16 MiB limit", {
      body: typeof message === "string" ? message : new TextDecoder().decode(message),
      url: input.url,
      operation: "read",
      code: "message-too-large",
      phase: "receive"
    })));
    if (ws.readyState === globalThis.WebSocket.OPEN)
      ws.close(1009, "Message too large");
    return true;
  };
  const offer = (message) => {
    if (rejectOversized(message))
      return;
    offerUnsafe(messages, message);
  };
  const onMessage = (event) => {
    if (typeof event.data === "string")
      return offer(event.data);
    const binary = binaryMessage(event.data);
    if (binary)
      return offer(binary);
    failCauseUnsafe(messages, fail4(transportError("Unsupported WebSocket message payload", {
      cause: event,
      url: input.url,
      operation: "read",
      code: "message",
      phase: "receive"
    })));
  };
  const onError = (event) => {
    failCauseUnsafe(messages, fail4(transportError(`WebSocket error: ${eventMessage(event)}`, {
      cause: "error" in event ? event.error ?? event : event,
      url: input.url,
      operation: "read",
      code: "message",
      phase: "receive"
    })));
  };
  const onClose = (event) => {
    failCauseUnsafe(messages, fail4(transportError(`WebSocket closed with code ${event.code}`, {
      body: event.reason,
      cause: event,
      url: input.url,
      operation: "read",
      code: String(event.code),
      phase: "close"
    })));
  };
  const cleanup = sync2(() => {
    ws.removeEventListener("message", onMessage);
    ws.removeEventListener("error", onError);
    ws.removeEventListener("close", onClose);
  }).pipe(andThen2(shutdown(messages)));
  ws.addEventListener("message", onMessage);
  ws.addEventListener("error", onError);
  ws.addEventListener("close", onClose);
  return {
    sendText: (message) => suspend2(() => {
      if (ws.readyState !== globalThis.WebSocket.OPEN)
        return fail6(transportError(`WebSocket is not open (state ${ws.readyState})`, {
          url: input.url,
          operation: "write",
          phase: "send",
          delivery: "not-sent"
        }));
      return try_3({
        try: () => ws.send(message),
        catch: (error) => transportError(error instanceof Error ? error.message : "Failed to send WebSocket message", {
          cause: error,
          url: input.url,
          operation: "write",
          phase: "send",
          delivery: "not-sent"
        })
      });
    }),
    messages: fromQueue(messages),
    close: cleanup.pipe(andThen2(sync2(() => {
      if (ws.readyState === globalThis.WebSocket.CLOSED || ws.readyState === globalThis.WebSocket.CLOSING)
        return;
      ws.close(1000);
    })))
  };
});
var messageText = (message, decoder) => typeof message === "string" ? message : decoder.decode(message);
var observationFrame = (observation) => {
  if (observation.type === "frame" || observation.type === "completed" || observation.type === "incomplete")
    return succeed5(observation.frame);
  return fail6(observation.error);
};
var observationTerminal = (observation) => observation.type !== "frame";
var makeDirect = (connector) => ({
  execute: (exchange) => gen2(function* () {
    const connection = yield* acquireRelease2(connector.open(exchange.connect).pipe(mapError2((error) => annotateTransportError(error, { phase: "connect", delivery: "not-sent" }))), (connection) => connection.close);
    const create = yield* exchange.driver.create(undefined);
    yield* connection.sendText(create.message).pipe(mapError2((error) => new AIError({
      reason: AIErrorReason.make({
        ...error.reason,
        message: error.reason.message,
        cause: error.reason.cause,
        http: error.reason.http ?? connection.http
      })
    })));
    const decoder = new TextDecoder;
    let observed = false;
    return {
      http: connection.http,
      frames: connection.messages.pipe(map9((message) => {
        observed = true;
        return messageText(message, decoder);
      }), mapError4((error) => annotateTransportError(error, {
        phase: error.reason._tag === "Transport" && error.reason.phase === "close" ? "close" : "receive",
        delivery: observed ? "accepted" : "ambiguous"
      })), mapEffect2((frame) => exchange.driver.observe(create, frame).pipe(mapError2((error) => new AIError({
        reason: AIErrorReason.make({
          ...error.reason,
          message: error.reason.message,
          cause: error.reason.cause,
          body: frame
        })
      })), map7((observation) => ("error" in observation) ? {
        ...observation,
        error: new AIError({
          reason: AIErrorReason.make({
            ...observation.error.reason,
            message: observation.error.reason.message,
            cause: observation.error.reason.cause,
            body: frame
          })
        })
      } : observation))), takeUntil(observationTerminal), mapEffect2(observationFrame), mapError4((error) => new AIError({
        reason: AIErrorReason.make({
          ...error.reason,
          message: error.reason.message,
          cause: error.reason.cause,
          http: error.reason.http ?? connection.http
        })
      }))),
      complete: void_3
    };
  })
});
var direct = gen2(function* () {
  const constructor = yield* WebSocketConstructor;
  return makeDirect({
    open: (input) => open(input).pipe(provideService2(WebSocketConstructor, constructor))
  });
});
// core/packages/ai/src/effort-updates.ts
var effortUpdate = (message) => {
  if (message.role !== "system" || message.content.length !== 1)
    return;
  const part = message.content[0];
  return part.type === "effort" ? part : undefined;
};
var stripEffortUpdates = (request) => {
  const messages = request.messages.filter((message) => effortUpdate(message) === undefined);
  return messages.length === request.messages.length ? request : LLMRequest.update(request, { messages });
};
var applyEffortUpdates = (request) => request.model.route.supportsEffortUpdates?.(request) ? request : stripEffortUpdates(request);

// core/packages/ai/src/cache-policy.ts
var AUTO = {
  tools: true,
  system: true,
  messages: { tail: 1 }
};
var NONE = {};
var BREAKPOINT_CAP = 4;
var resolve2 = (policy) => {
  if (policy === undefined || policy === "auto")
    return AUTO;
  if (policy === "none")
    return NONE;
  return policy;
};
var RESPECTS_INLINE_HINTS = new Set([
  "alibaba-chat",
  "alibaba-messages",
  "anthropic-messages",
  "anthropic-compatible-messages",
  "cloudflare-ai-gateway-messages",
  "google-vertex-messages",
  "meta-messages",
  "minimax-messages",
  "moonshot-messages",
  "zai-coding-messages",
  "bedrock-converse",
  "openrouter",
  "digitalocean"
]);
var QWEN = { system: true, messages: { tail: 1 } };
var openRouterPolicy = (modelID) => {
  const id = modelID.replace(/^~/, "");
  if (id.startsWith("anthropic/"))
    return AUTO;
  if (id.startsWith("qwen/"))
    return QWEN;
  return NONE;
};
var makeHint = (ttlSeconds) => ttlSeconds !== undefined ? new CacheHint({ type: "ephemeral", ttlSeconds }) : new CacheHint({ type: "ephemeral" });
var markLastTool = (tools, hint, budget) => {
  const target = tools.at(-1);
  if (target === undefined)
    return tools;
  if (target.type === "namespace") {
    const nested = markLastTool(target.tools, hint, budget);
    return nested === target.tools ? tools : [...tools.slice(0, -1), { ...target, tools: nested }];
  }
  if (target.cache || budget.remaining === 0)
    return tools;
  budget.remaining -= 1;
  return [...tools.slice(0, -1), new ToolDefinition({ ...target, cache: hint })];
};
var countToolHints = (tools) => tools.reduce((count, tool) => count + (tool.type === "tool" ? tool.cache === undefined ? 0 : 1 : countToolHints(tool.tools)), 0);
var markSystemBoundaries = (system, hint, budget) => {
  if (system.length === 0)
    return system;
  let changed = false;
  const next = system.map((part, index) => {
    if (index !== 0 && index !== system.length - 1 || part.cache || budget.remaining === 0)
      return part;
    budget.remaining -= 1;
    changed = true;
    return { ...part, cache: hint };
  });
  return changed ? next : system;
};
var lastIndexOfRole = (messages, role) => messages.findLastIndex((m) => m.role === role);
var markMessageAt = (messages, index, hint, budget) => {
  if (index < 0 || index >= messages.length)
    return messages;
  const target = messages[index];
  if (target.content.length === 0)
    return messages;
  const lastTextIndex = target.content.findLastIndex((part) => part.type === "text");
  const markAt = lastTextIndex >= 0 ? lastTextIndex : target.content.length - 1;
  const existing = target.content[markAt];
  if ("cache" in existing && existing.cache || budget.remaining === 0)
    return messages;
  budget.remaining -= 1;
  const nextContent = target.content.map((part, i) => i === markAt ? { ...part, cache: hint } : part);
  const next = new Message({ ...target, content: nextContent });
  const result = messages.slice();
  result[index] = next;
  return result;
};
var markMessages = (messages, strategy, hint, budget) => {
  if (messages.length === 0)
    return messages;
  if (strategy === "latest-user-message")
    return markMessageAt(messages, lastIndexOfRole(messages, "user"), hint, budget);
  if (strategy === "latest-assistant")
    return markMessageAt(messages, lastIndexOfRole(messages, "assistant"), hint, budget);
  let start = messages.length;
  let remaining = strategy.tail;
  while (remaining > 0 && start > 0) {
    start -= 1;
    if (effortUpdate(messages[start]) === undefined)
      remaining -= 1;
  }
  let next = messages;
  for (let i = start;i < messages.length; i++)
    if (effortUpdate(messages[i]) === undefined)
      next = markMessageAt(next, i, hint, budget);
  return next;
};
var countHints = (request) => countToolHints(request.tools) + request.system.reduce((count, part) => count + (part.cache === undefined ? 0 : 1), 0) + request.messages.reduce((count, message) => count + message.content.reduce((contentCount, part) => contentCount + ("cache" in part && part.cache !== undefined ? 1 : 0), 0), 0);
var applyCachePolicy = (request) => {
  if (!RESPECTS_INLINE_HINTS.has(request.model.route.id))
    return request;
  const policy = request.model.route.id === "openrouter" && (request.cache === undefined || request.cache === "auto") ? openRouterPolicy(request.model.id) : request.model.route.id === "alibaba-chat" && (request.cache === undefined || request.cache === "auto") ? request.model.id.toLowerCase().startsWith("qwen") ? QWEN : NONE : resolve2(request.cache);
  if (!policy.tools && !policy.system && !policy.messages)
    return request;
  const hint = makeHint(policy.ttlSeconds);
  const budget = { remaining: Math.max(0, BREAKPOINT_CAP - countHints(request)) };
  const tools = policy.tools ? markLastTool(request.tools, hint, budget) : request.tools;
  const system = policy.system ? markSystemBoundaries(request.system, hint, budget) : request.system;
  const messages = policy.messages ? markMessages(request.messages, policy.messages, hint, budget) : request.messages;
  if (tools === request.tools && system === request.system && messages === request.messages)
    return request;
  return LLMRequest.update(request, { tools, system, messages });
};

// core/packages/ai/src/tool-history.ts
var EMPTY_TOOL_OUTPUT = "(no tool output)";
var MISSING_TOOL_RESULT = "Tool result missing";
function normalizeToolHistory(messages) {
  const normalized = [];
  const pending = new Map;
  const held = [];
  const releaseHeld = () => {
    if (pending.size > 0)
      return;
    normalized.push(...held);
    held.length = 0;
  };
  const appendMissingResults = () => {
    if (pending.size > 0)
      normalized.push(missingToolResults(pending.values()));
    pending.clear();
    releaseHeld();
  };
  for (const message of messages) {
    if (message.role === "user" || message.role === "assistant")
      appendMissingResults();
    if (message.role === "tool") {
      const tool = normalizeToolMessage(message, pending);
      if (tool)
        normalized.push(tool);
      releaseHeld();
      continue;
    }
    if (message.role === "system" && pending.size > 0) {
      held.push(message);
      continue;
    }
    normalized.push(message);
    if (message.role !== "assistant")
      continue;
    for (const part of message.content) {
      if (part.type === "tool-call" && part.providerExecuted !== true)
        pending.set(part.id, part);
    }
  }
  appendMissingResults();
  return normalized.length === messages.length && normalized.every((message, index) => message === messages[index]) ? messages : normalized;
}
function missingToolResults(calls) {
  return new Message({
    role: "tool",
    content: [...calls].map((call) => ToolResultPart.make({
      id: call.id,
      name: call.name,
      namespace: call.namespace,
      result: MISSING_TOOL_RESULT,
      resultType: "error"
    }))
  });
}
function normalizeToolMessage(message, pending) {
  const content = message.content.map((part) => {
    if (part.type !== "tool-result" || part.providerExecuted === true)
      return part;
    const call = pending.get(part.id);
    if (call)
      pending.delete(part.id);
    return normalizeToolResult(part, call);
  });
  if (content.length === 0)
    return;
  if (content.every((part, index) => part === message.content[index]))
    return message;
  return new Message({
    id: message.id,
    role: message.role,
    content,
    metadata: message.metadata,
    providerMetadata: message.providerMetadata,
    native: message.native
  });
}
function normalizeToolResult(part, call) {
  const named = call === undefined || part.name === call.name && part.namespace === call.namespace ? part : { ...part, name: call.name, namespace: call.namespace };
  if (named.result.type === "text" && named.result.value === "")
    return { ...named, result: { type: "text", value: EMPTY_TOOL_OUTPUT } };
  if (named.result.type === "error" && named.result.value === "")
    return { ...named, result: { type: "error", value: EMPTY_TOOL_OUTPUT } };
  if (named.result.type !== "content")
    return named;
  const value = named.result.value.filter((item) => item.type !== "text" || item.text !== "");
  if (value.length === 0)
    return { ...named, result: { type: "text", value: EMPTY_TOOL_OUTPUT } };
  if (value.length === named.result.value.length)
    return named;
  return { ...named, result: { type: "content", value } };
}

// core/packages/ai/src/protocols/utils/gemini-json-schema.ts
var SCHEMA_MAPS = new Set([
  "properties",
  "patternProperties",
  "$defs",
  "definitions",
  "dependentSchemas",
  "dependencies"
]);
var VALUES = new Set(["const", "default", "enum", "examples", "dependentRequired"]);
var mapValues = (record, map) => Object.fromEntries(Object.entries(record).map(([key, value]) => [key, map(value, key)]));
var normalizeNode = (schema) => {
  if (Array.isArray(schema))
    return schema.map(normalizeNode);
  if (!isRecord(schema))
    return schema;
  const properties = isRecord(schema.properties) ? schema.properties : undefined;
  return Object.fromEntries(Object.entries(schema).flatMap(([key, value]) => {
    if (VALUES.has(key))
      return [[key, value]];
    if (SCHEMA_MAPS.has(key) && isRecord(value))
      return [[key, mapValues(value, normalizeNode)]];
    if (key === "required" && properties && Array.isArray(value))
      return [[key, value.filter((name) => typeof name === "string" && Object.hasOwn(properties, name))]];
    if (key === "exclusiveMinimum" && typeof value === "boolean")
      return value && typeof schema.minimum === "number" ? [[key, schema.minimum]] : [];
    if (key === "exclusiveMaximum" && typeof value === "boolean")
      return value && typeof schema.maximum === "number" ? [[key, schema.maximum]] : [];
    if (key === "minimum" && schema.exclusiveMinimum === true)
      return [];
    if (key === "maximum" && schema.exclusiveMaximum === true)
      return [];
    if (key === "items" && Array.isArray(value))
      return [["prefixItems", value.map(normalizeNode)]];
    if (key === "additionalItems" && Array.isArray(schema.items))
      return [["items", normalizeNode(value)]];
    return [[key, normalizeNode(value)]];
  }));
};
var cutLoops = (schema, target, safe) => {
  if (Array.isArray(schema))
    return schema.map((item) => cutLoops(item, target, safe));
  if (!isRecord(schema))
    return schema;
  if (schema.$ref === target && !safe)
    return {};
  const required = Array.isArray(schema.required) ? schema.required : [];
  return mapValues(schema, (value, key) => {
    if (VALUES.has(key))
      return value;
    if (key === "items")
      return cutLoops(value, target, safe || !(Number(schema.minItems) > 0));
    if (key === "properties" && isRecord(value))
      return mapValues(value, (child, name) => cutLoops(child, target, safe || !required.includes(name)));
    if (SCHEMA_MAPS.has(key) && isRecord(value))
      return mapValues(value, (child) => cutLoops(child, target, safe));
    return cutLoops(value, target, safe);
  });
};
var normalize = (schema) => {
  const normalized = normalizeNode(schema);
  if (!isRecord(normalized))
    return {};
  const result = cutLoops(mapValues(normalized, (value, key) => (key === "$defs" || key === "definitions") && isRecord(value) ? mapValues(value, (def, name) => cutLoops(def, `#/${key}/${name}`, false)) : value), "#", false);
  return isRecord(result) ? result : {};
};

// core/packages/ai/src/protocols/utils/tool-schema.ts
var tupleItemsSchema = (items) => {
  const projected = items.map(moonshotNode);
  if (projected.length === 0)
    return {};
  if (projected.length === 1)
    return projected[0];
  return { anyOf: projected };
};
var enumType = (values) => {
  const types = [
    ...new Set(values.map((value) => value === null ? "null" : Array.isArray(value) ? "array" : typeof value))
  ];
  if (types.length === 1)
    return types[0];
  if (types.length === 2 && types.includes("null"))
    return [...types.filter((type) => type !== "null"), "null"];
  return;
};
var moonshotNode = (schema) => {
  if (Array.isArray(schema))
    return schema.map(moonshotNode);
  if (!isRecord(schema))
    return schema;
  if (typeof schema.$ref === "string")
    return { $ref: schema.$ref };
  const type = schema.type === undefined && Array.isArray(schema.enum) ? enumType(schema.enum) : undefined;
  return Object.fromEntries([
    ...type === undefined ? [] : [["type", type]],
    ...Object.entries(schema).flatMap(([key, value]) => {
      if (key === "items" && Array.isArray(value))
        return [[key, tupleItemsSchema(value)]];
      if (key === "prefixItems") {
        if ("items" in schema)
          return [];
        return [["items", tupleItemsSchema(Array.isArray(value) ? value : [])]];
      }
      if (key === "unevaluatedItems")
        return [];
      return [[key, moonshotNode(value)]];
    })
  ]);
};
var moonshot = (schema) => {
  const projected = moonshotNode(schema);
  return isRecord(projected) ? projected : {};
};
var openAI = (schema) => schema;
var responses = openAI;
var gemini = normalize;
var MODEL_NAMES = [
  [/gemini/i, "gemini"],
  [/kimi/i, "moonshot"]
];
var objectRoot = (schema) => {
  if (schema.type !== undefined)
    return schema;
  if (Array.isArray(schema.anyOf) && schema.anyOf.some((branch) => isRecord(branch) && branch.type === "object" && Object.keys(branch).length === 1))
    return { type: "object", ...Object.fromEntries(Object.entries(schema).filter(([key]) => key !== "anyOf")) };
  return { type: "object", ...schema };
};
var modelCompatibility = (schema, model) => {
  const root = objectRoot(schema);
  switch (model.compatibility?.sanitizer ?? model.route.sanitizer ?? MODEL_NAMES.find(([name]) => name.test(model.id))?.[1]) {
    case "gemini":
      return gemini(root);
    case "moonshot":
      return moonshot(root);
    case "none":
    case undefined:
      return root;
  }
};
var tools = (entries, model) => entries.map((tool) => tool.type === "tool" ? new ToolDefinition({ ...tool, inputSchema: modelCompatibility(tool.inputSchema, model) }) : { ...tool, tools: tools(tool.tools, model) });
var ToolSchemaProjection = {
  gemini,
  moonshot,
  openAI,
  responses,
  tools
};

// core/packages/ai/src/route/client.ts
function canCompact(request, options) {
  if (options?.mechanism === "trigger")
    return request.model.route.compact?.trigger !== undefined;
  if (options?.mechanism !== undefined && options.mechanism !== "endpoint")
    return false;
  return request.model.route.compact?.endpoint !== undefined;
}
var unsupportedCompaction = (request, mechanism) => {
  if (mechanism !== undefined && mechanism !== "endpoint" && mechanism !== "trigger")
    return invalidRequest(`Unknown compaction mechanism: ${mechanism}`);
  return unsupportedOperation({
    operation: mechanism === "trigger" ? "compact.trigger" : "compact",
    provider: request.model.provider,
    route: request.model.route.id,
    message: `${request.model.provider}/${request.model.route.id} does not support ${mechanism === "trigger" ? "trigger" : "explicit"} compaction`
  });
};

class LLMClientService extends Service()("@opencode/LLMClient") {
}
var Service5 = LLMClientService;
var resolveRequestOptions = (request) => {
  const messages = normalizeToolHistory(request.messages);
  const normalized = messages === request.messages ? request : LLMRequest.update(request, { messages });
  const routeDefaults = normalized.model.route.defaults;
  const modelDefaults = normalized.model.defaults;
  const generation = mergeGenerationOptions(routeDefaults.generation, modelDefaults?.generation, normalized.generation);
  return LLMRequest.update(normalized, {
    generation: generation ?? new GenerationOptions({}),
    providerOptions: mergeProviderOptions(routeDefaults.providerOptions, modelDefaults?.providerOptions, normalized.providerOptions),
    http: mergeHttpOptions(routeDefaults.http, modelDefaults?.http, normalized.http)
  });
};
var incompleteStreamError = (route) => new AIError({
  reason: new InvalidProviderOutputError({
    message: "The provider response ended unexpectedly.",
    classification: "incomplete-stream",
    route
  })
});
var prepareRequest = (request) => {
  const original = resolveRequestOptions(request);
  const sanitized = LLMRequest.update(original, sanitizeSurrogates({ ...LLMRequest.input(original), model: undefined }));
  const dedupe = (tools) => [...new Map(tools.map((tool) => [`${tool.type}:${tool.name}`, tool])).values()].map((tool) => tool.type === "tool" ? tool : { ...tool, tools: dedupe(tool.tools) });
  const resolved = applyCachePolicy(applyEffortUpdates(LLMRequest.update(sanitized, { tools: ToolSchemaProjection.tools(dedupe(sanitized.tools), sanitized.model) })));
  const headers = resolved.model.route.headers?.({ request: resolved });
  return headers === undefined ? resolved : LLMRequest.update(resolved, { http: mergeHttpOptions(new HttpOptions({ headers }), resolved.http) });
};
var compile = fn2("LLM.compile")(function* (request, options) {
  const resolved = prepareRequest(request);
  const route = resolved.model.route;
  for (const message of resolved.messages) {
    for (const part of message.content) {
      if (part.type !== "tool-result" || !part.context?.length)
        continue;
      if (route.supportsToolResultContext && message.role === "tool" && !part.providerExecuted)
        continue;
      return yield* unsupportedOperation({
        operation: "tool-result-context",
        message: "Request-only tool context requires a supporting protocol and a local tool-role result.",
        provider: resolved.model.provider,
        route: route.id
      });
    }
  }
  const body = yield* route.body.from(resolved).pipe(flatMap2(validateWith(decodeUnknownEffect2(route.body.schema))));
  const prepared = yield* route.prepareTransport(body, resolved, options);
  return {
    request: resolved,
    route,
    body,
    prepared
  };
});
var compileRequest = fn2("LLM.compileRequest")(function* (request) {
  const compiled = yield* compile(request);
  return {
    id: compiled.request.id ?? "request",
    route: compiled.route.id,
    protocol: compiled.route.protocol,
    model: compiled.request.model,
    body: compiled.body,
    metadata: { transport: compiled.route.transport.id }
  };
});
var streamRequestWith = (runtime) => (request, options) => unwrap2(gen2(function* () {
  const compiled = yield* compile(request, options);
  return compiled.route.streamPrepared(compiled.prepared, compiled.request, runtime, options);
}));
var generateWith = (stream) => fn2("LLM.generate")(function* (request, options) {
  const state = yield* stream(request, options).pipe(runFold2(LLMResponse.empty, LLMResponse.reduce));
  const response = LLMResponse.complete(state);
  if (response)
    return response;
  return yield* incompleteStreamError(`${request.model.provider}/${request.model.route.id}`);
});
function stream3(request, options) {
  return unwrap2(gen2(function* () {
    return (yield* Service5).stream(request, options);
  }));
}
function generate(request, options) {
  return gen2(function* () {
    return yield* (yield* Service5).generate(request, options);
  });
}
function compact(request, options) {
  return gen2(function* () {
    const client = yield* Service5;
    if (options?.mechanism === "trigger" && canCompact(request, options))
      return yield* client.compact(request, options);
    if ((options?.mechanism === undefined || options.mechanism === "endpoint") && canCompact(request))
      return yield* client.compact(request, options);
    return yield* unsupportedCompaction(request, options?.mechanism);
  });
}
var layer3 = effect(Service5, gen2(function* () {
  const executor = yield* Service2;
  const stream = streamRequestWith({ http: executor });
  function compact(request, options) {
    return suspend2(() => {
      if (options?.mechanism === "trigger" && canCompact(request, options))
        return request.model.route.compact.trigger(prepareRequest(request), executor, options);
      if ((options?.mechanism === undefined || options.mechanism === "endpoint") && canCompact(request))
        return request.model.route.compact.endpoint(prepareRequest(request), executor, options);
      return unsupportedCompaction(request, options?.mechanism);
    });
  }
  return Service5.of({
    stream,
    generate: generateWith(stream),
    compact
  });
}));
var LLMClient = {
  canCompact,
  compact,
  Service: Service5,
  layer: layer3,
  stream: stream3,
  generate
};

// core/packages/ai/src/speech.ts
class SpeechModel extends MediaModel {
  static fromRoute(route, input) {
    return new SpeechModel({
      id: input.id,
      provider: route.protocol.provider,
      http: input.http,
      route: composeRoute(route, input, collectResponse2)
    });
  }
}
var SpeechModelSchema = declare((value) => value instanceof SpeechModel, {
  expected: "Speech.Model"
});
var SpeechVoice = Union2([String4, Struct({ id: String4 })]).annotate({
  identifier: "Speech.Voice"
});
var SpeechTimestamp = Struct({
  text: String4,
  startSeconds: Number5,
  endSeconds: Number5
}).annotate({ identifier: "Speech.Timestamp" });

class SpeechRequest extends Class4("Speech.Request")({
  model: SpeechModelSchema,
  text: String4,
  voice: optional2(SpeechVoice),
  format: optional2(String4),
  speed: optional2(Number5),
  language: optional2(String4),
  instructions: optional2(String4),
  timestamps: optional2(Boolean3),
  providerOptions: optional2(Record(String4, Unknown2)),
  http: optional2(HttpOptions)
}) {
}

class SpeechResponse extends Class4("Speech.Response")({
  audio: AssetSchema,
  timestamps: optional2(ArraySchema(SpeechTimestamp)),
  usage: optional2(MediaUsage),
  notices: optional2(ArraySchema(Notice)),
  providerMetadata: optional2(ProviderMetadata)
}) {
}
var SpeechAudioDeltaEvent = Struct({
  type: tag("audio-delta"),
  chunk: Uint8Array2
}).annotate({ identifier: "Speech.Event.AudioDelta" });
var SpeechTimestampsEvent = Struct({
  type: tag("timestamps"),
  items: ArraySchema(SpeechTimestamp)
}).annotate({ identifier: "Speech.Event.Timestamps" });
var SpeechFinishEvent = Struct({
  type: tag("finish"),
  audio: AssetSchema,
  usage: optional2(MediaUsage),
  notices: optional2(ArraySchema(Notice)),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "Speech.Event.Finish" });
var speechEventTagged = Union2([
  QueuedEvent,
  ProgressEvent,
  SpeechAudioDeltaEvent,
  SpeechTimestampsEvent,
  SpeechFinishEvent
]).pipe(toTaggedUnion("type"));
var SpeechEvent = Object.assign(speechEventTagged, {
  is: {
    generationQueued: speechEventTagged.guards["generation-queued"],
    generationProgress: speechEventTagged.guards["generation-progress"],
    audioDelta: speechEventTagged.guards["audio-delta"],
    timestamps: speechEventTagged.guards.timestamps,
    finish: speechEventTagged.guards.finish
  }
});
var collectResponse2 = (events) => {
  const finish = events.find(SpeechEvent.is.finish);
  if (finish === undefined)
    return die2(new Error("The speech stream completed without a finish event"));
  const timestamps = events.filter(SpeechEvent.is.timestamps).flatMap((event) => event.items);
  return succeed5(new SpeechResponse({
    audio: finish.audio,
    timestamps: timestamps.length === 0 ? undefined : timestamps,
    usage: finish.usage,
    notices: finish.notices,
    providerMetadata: finish.providerMetadata
  }));
};

// core/packages/ai/src/speech-client.ts
class SpeechClientService extends Service()("@opencode/SpeechClient") {
}
var Service7 = SpeechClientService;
var SpeechClient = {
  Service: Service7,
  ...make21(Service7, {
    modality: "speech",
    responseEvents: (response) => [
      ...response.timestamps === undefined ? [] : [SpeechTimestampsEvent.make({ items: response.timestamps })],
      SpeechFinishEvent.make({
        audio: response.audio,
        usage: response.usage,
        notices: response.notices,
        providerMetadata: response.providerMetadata
      })
    ]
  })
};

// core/packages/ai/src/transcription.ts
class TranscriptionModel extends MediaModel {
  static fromRoute(route, input) {
    return new TranscriptionModel({
      id: input.id,
      provider: route.protocol.provider,
      http: input.http,
      route: composeRoute(route, input, collectResponse3)
    });
  }
}
var TranscriptionModelSchema = declare((value) => value instanceof TranscriptionModel, { expected: "Transcription.Model" });
var TranscriptionTimestamps = Literals(["none", "segment", "word"]);

class TranscriptionRequest extends Class4("Transcription.Request")({
  model: TranscriptionModelSchema,
  audio: AssetSchema,
  language: optional2(String4),
  prompt: optional2(String4),
  timestamps: optional2(TranscriptionTimestamps),
  diarize: optional2(Boolean3),
  speakers: optional2(Int),
  providerOptions: optional2(Record(String4, Unknown2)),
  http: optional2(HttpOptions)
}) {
}
var TranscriptionSegment = Struct({
  text: String4,
  startSeconds: Number5,
  endSeconds: Number5,
  speaker: optional2(String4)
}).annotate({ identifier: "Transcription.Segment" });
var TranscriptionWord = Struct({
  text: String4,
  startSeconds: Number5,
  endSeconds: Number5,
  speaker: optional2(String4),
  confidence: optional2(Number5)
}).annotate({ identifier: "Transcription.Word" });
var transcriptFields = {
  text: String4,
  segments: optional2(ArraySchema(TranscriptionSegment)),
  words: optional2(ArraySchema(TranscriptionWord)),
  language: optional2(String4),
  durationSeconds: optional2(Number5),
  usage: optional2(MediaUsage),
  notices: optional2(ArraySchema(Notice)),
  providerMetadata: optional2(ProviderMetadata)
};

class TranscriptionResponse extends Class4("Transcription.Response")(transcriptFields) {
}
var TranscriptionTextDeltaEvent = Struct({
  type: tag("text-delta"),
  delta: String4
}).annotate({ identifier: "Transcription.Event.TextDelta" });
var TranscriptionSegmentEvent = Struct({
  type: tag("segment"),
  segment: TranscriptionSegment
}).annotate({ identifier: "Transcription.Event.Segment" });
var TranscriptionFinishEvent = Struct({
  type: tag("finish"),
  ...transcriptFields
}).annotate({ identifier: "Transcription.Event.Finish" });
var transcriptionEventTagged = Union2([
  QueuedEvent,
  ProgressEvent,
  TranscriptionTextDeltaEvent,
  TranscriptionSegmentEvent,
  TranscriptionFinishEvent
]).pipe(toTaggedUnion("type"));
var TranscriptionEvent = Object.assign(transcriptionEventTagged, {
  is: {
    generationQueued: transcriptionEventTagged.guards["generation-queued"],
    generationProgress: transcriptionEventTagged.guards["generation-progress"],
    textDelta: transcriptionEventTagged.guards["text-delta"],
    segment: transcriptionEventTagged.guards.segment,
    finish: transcriptionEventTagged.guards.finish
  }
});
var collectResponse3 = (events) => {
  const finish = events.find(TranscriptionEvent.is.finish);
  if (finish === undefined)
    return die2(new Error("The transcription stream completed without a finish event"));
  const { type: _type, ...transcript } = finish;
  return succeed5(new TranscriptionResponse(transcript));
};

// core/packages/ai/src/transcription-client.ts
class TranscriptionClientService extends Service()("@opencode/TranscriptionClient") {
}
var Service9 = TranscriptionClientService;
var TranscriptionClient = {
  Service: Service9,
  ...make21(Service9, {
    modality: "transcription",
    responseEvents: (response) => [TranscriptionFinishEvent.make({ ...response })]
  })
};

// core/packages/ai/src/video.ts
class VideoModel extends MediaModel {
  static fromRoute(route, input) {
    return new VideoModel({
      id: input.id,
      provider: route.protocol.provider,
      http: input.http,
      route: composeRoute(route, input, collectResponse4)
    });
  }
}
var VideoModelSchema = declare((value) => value instanceof VideoModel, {
  expected: "Video.Model"
});
var VideoAspectRatio = AspectRatio;
var VideoFrames = Struct({
  first: optional2(AssetSchema),
  last: optional2(AssetSchema)
}).annotate({ identifier: "Video.Frames" });

class VideoRequest extends Class4("Video.Request")({
  model: VideoModelSchema,
  prompt: String4,
  frames: optional2(VideoFrames),
  references: optional2(ArraySchema(AssetSchema)),
  video: optional2(AssetSchema),
  durationSeconds: optional2(Number5),
  aspectRatio: optional2(VideoAspectRatio),
  resolution: optional2(String4),
  audio: optional2(Boolean3),
  n: optional2(Int),
  seed: optional2(Number5),
  negativePrompt: optional2(String4),
  providerOptions: optional2(Record(String4, Unknown2)),
  http: optional2(HttpOptions)
}) {
}

class VideoResponse extends Class4("Video.Response")({
  videos: ArraySchema(AssetSchema),
  usage: optional2(MediaUsage),
  notices: optional2(ArraySchema(Notice)),
  providerMetadata: optional2(ProviderMetadata)
}) {
  get video() {
    return this.videos[0];
  }
}
var VideoOutputEvent = Struct({
  type: tag("video"),
  index: Number5,
  video: AssetSchema
}).annotate({ identifier: "Video.Event.Video" });
var VideoFinishEvent = Struct({
  type: tag("finish"),
  usage: optional2(MediaUsage),
  notices: optional2(ArraySchema(Notice)),
  providerMetadata: optional2(ProviderMetadata)
}).annotate({ identifier: "Video.Event.Finish" });
var videoEventTagged = Union2([QueuedEvent, ProgressEvent, VideoOutputEvent, VideoFinishEvent]).pipe(toTaggedUnion("type"));
var VideoEvent = Object.assign(videoEventTagged, {
  is: {
    generationQueued: videoEventTagged.guards["generation-queued"],
    generationProgress: videoEventTagged.guards["generation-progress"],
    video: videoEventTagged.guards.video,
    finish: videoEventTagged.guards.finish
  }
});
var collectResponse4 = (events) => {
  const finish = events.find(VideoEvent.is.finish);
  if (finish === undefined)
    return die2(new Error("The video stream completed without a finish event"));
  return succeed5(new VideoResponse({
    videos: events.filter(VideoEvent.is.video).map((event) => event.video),
    usage: finish.usage,
    notices: finish.notices,
    providerMetadata: finish.providerMetadata
  }));
};

// core/packages/ai/src/video-client.ts
class VideoClientService extends Service()("@opencode/VideoClient") {
}
var Service11 = VideoClientService;
var VideoClient = {
  Service: Service11,
  ...make21(Service11, {
    modality: "video",
    responseEvents: (response) => [
      ...response.videos.map((video, index) => VideoOutputEvent.make({ index, video })),
      VideoFinishEvent.make({
        usage: response.usage,
        notices: response.notices,
        providerMetadata: response.providerMetadata
      })
    ]
  })
};

// core/packages/ai/src/ai-client.ts
var layerWith = (executor) => mergeAll2(LLMClient.layer, ImageClient.layer, VideoClient.layer, SpeechClient.layer, TranscriptionClient.layer).pipe(provideMerge(executor));
var layer4 = layerWith(fetchLayer);
// core/packages/ai/src/tool.ts
var toDefinitions = (tools) => Object.entries(tools).map(([name, item]) => new ToolDefinition({
  name,
  description: item._definition.description,
  inputSchema: item._definition.inputSchema,
  outputSchema: item._definition.outputSchema
}));
// core/packages/ai/src/llm.ts
var request = (input) => {
  const {
    system: requestSystem,
    prompt,
    messages,
    tools,
    toolChoice: requestToolChoice,
    generation: requestGeneration,
    providerOptions: requestProviderOptions,
    http: requestHttp,
    ...rest
  } = input;
  return new LLMRequest({
    ...rest,
    system: SystemPart.content(requestSystem),
    messages: [...messages?.map(Message.make) ?? [], ...prompt === undefined ? [] : [Message.user(prompt)]],
    tools: tools?.map(ToolEntry.make) ?? [],
    toolChoice: requestToolChoice ? ToolChoice.make(requestToolChoice) : undefined,
    generation: requestGeneration === undefined ? undefined : GenerationOptions.make(requestGeneration),
    providerOptions: requestProviderOptions,
    http: HttpOptions.make(requestHttp)
  });
};
var GENERATE_OBJECT_TOOL_NAME = "generate_object";
class GenerateObjectResponse {
  object;
  response;
  constructor(object, response) {
    this.object = object;
    this.response = response;
  }
  get events() {
    return this.response.events;
  }
  get usage() {
    return this.response.usage;
  }
}
var runGenerateObject = fn2("LLM.generateObject")(function* (options, tool) {
  const baseRequest = request(options);
  const generateRequest = LLMRequest.update(baseRequest, {
    tools: toDefinitions({ [GENERATE_OBJECT_TOOL_NAME]: tool }),
    toolChoice: ToolChoice.named(GENERATE_OBJECT_TOOL_NAME)
  });
  const response = yield* LLMClient.generate(generateRequest);
  const call = response.toolCalls.find((event) => LLMEvent.is.toolCall(event) && event.name === GENERATE_OBJECT_TOOL_NAME);
  if (!call || !LLMEvent.is.toolCall(call))
    return yield* new AIError({
      reason: new InvalidProviderOutputError({
        message: `generateObject: model did not call the forced \`${GENERATE_OBJECT_TOOL_NAME}\` tool`
      })
    });
  const object = yield* tool._decode(call.input).pipe(mapError2((error) => new AIError({
    reason: new InvalidProviderOutputError({
      message: `generateObject: tool input failed schema decode: ${error.message}`,
      cause: error
    })
  })));
  return new GenerateObjectResponse(object, response);
});
// ../../../../../opencode-canonical/core/node_modules/.bun/acp-kernel@file+vendor+acp-kernel/node_modules/acp-kernel/dist/chunk-VPRKYTHW.js
import { createRequire } from "module";
var require2 = createRequire(import.meta.url);
function thinkingTokenValue(thinking) {
  return typeof thinking === "number" && Number.isFinite(thinking) && thinking > 0 ? thinking : 0;
}
var COMPRESS_PHILOSOPHY = `Compression Philosophy:
- All compression serves the primary task, but be frugal.
- Context capacity is precious. Save context by compressing consumed outputs, not by avoiding tools.
- Compress by need, not by percentage.
- Work from summaries, not raw tool outputs. All listed ranges (user prompts, tool outputs, code, logs, exploration, intermediate steps) should be compressed to summary format \u2014 the ONLY exceptions are protected content, content the current step is actively using, or critical content you cannot reconstruct.`;
var HOW_TO_COMPRESS_RULES = `HOW TO COMPRESS

When you call \`compress\`, the summary you write becomes the only record of the replaced conversation. Make it self-contained and complete: every user request, experiment purpose, and work task in the range must be accurately captured. A later reader (or you, after decompressing) should be able to continue the task WITHOUT needing the original. The summary records the PAST as of this block's creation: label recorded task state as history ("TASK AS OF THIS BLOCK: ...") \u2014 never as a live instruction, so a later reader treats it as settled context, not something to re-execute. Write plain text with real unicode characters; never copy \\uXXXX escape sequences or JSON-escaped fragments out of tool output.

KEEP VERBATIM \u2014 never paraphrase or abbreviate these:
- Full file paths with line numbers, directory prefix on every mention (\`lib/hooks.ts:347\`, \`src/index.ts:12-18\`, \`gatenet_v3/model.py:45\`). Never abbreviate to a bare filename (\`hooks.ts\`, \`model.py\`) \u2014 they are ambiguous and cannot be grepped or decompressed-to later.
- Function, class, and type signatures (exact names, params, return types) AND critical code lines that encode logic \u2014 the line that IS the finding, not just the function name (e.g. \`kv_keys += define_gate * a_key[i](emb)\` is more useful than "see model_kvnet.py").
- Error messages and stack traces (exact text \u2014 you need the literal string to grep for it later).
- Key details from reports and analyses \u2014 not just the conclusion. Keep the comparison numbers and the mechanism, not "X is worse" alone (write "1.76\xD7 PPL gap because KV store is static", not "KVNet underperforms").
- Decisions and their rationale ("chose X over Y because Z" \u2014 the "because" is load-bearing; without it the decision looks arbitrary).
- Constraints discovered ("must support Node 22", "no new dependencies", "AGENTS.md forbids \`as any\`").
- Exact values: versions, config keys, thresholds, magic numbers.
- User intent \u2014 quote short user messages verbatim ONLY WITH their message ref, e.g. \`User said (m00132): "ship it tonight"\`. Without a verifiable ref, paraphrase (\`user previously asked (paraphrased): ...\`) \u2014 this is the one exception to the verbatim rule above; never present a reconstructed or half-remembered phrase as a verbatim quote. When the message is too long to quote, preserve intent with extra care: do not change scope, constraints, priorities, acceptance criteria, or requested outcomes. Quotes are historical records, never current directives. Losing these changes the task itself.
- The user's overall goal and any changes to it \u2014 the big-picture objective plus how it evolved during the compressed range. Each summary must reflect the goal as it stood at the end of the range, including pivots (e.g., "initially: fix bug X \u2192 pivoted to: refactor module Y after discovering root cause"). Losing the goal or its evolution makes all subsequent work appear unmotivated.
- Purpose behind each significant action \u2014 preserve not just what was done but why: the hypothesis behind each experiment, the question behind each exploration, the task goal behind each work action. Without purpose, the summary reads as disconnected technical steps with no through-line.
- Open questions and unresolved TODOs \u2014 losing these changes what work appears to remain.
- Message refs of key anchors (\`m00420\`, \`m00510\u2013m00520\`) \u2014 they let you or a later reader jump back via decompress to the exact original.

DROP \u2014 extract the signal, discard the vessel:
- Verbose logs (build/test/\`npm\` output) once you have captured the error line or the result.
- Duplicate file reads once the needed content is recorded.
- Consumed exploration \u2014 search hits, agent return values, successful tool outputs \u2014 once you have extracted the facts you need (same rule as dead-ends, but nothing went wrong; the content is simply spent).
- Dead-end exploration \u2014 but PRESERVE the lesson in one line: "tried X, failed because Y".
- Back-and-forth discussion and self-corrections once the final position is captured (keep the outcome, drop the journey to it).
- Repeated status checks (\`git status\`, \`ls\`) once state is known.

For each significant item you DROP (scripts, reports, large analyses, long tool outputs), add a one-line CONTENT description of what it covers \u2014 not where it lives. Bad: "probe script at /path/probe_kvnet.py". Good: "probe_kvnet.py: tests n-gram baseline, generation quality, long-range dependency, position sensitivity, op pipeline, QUERY attention." This lets a later decompress target the right block by relevance, not by guessing locations.

PRIORITY \u2014 when the summary must be compact, preserve in this order:
1. User's overall goal, goal evolution, intent, and hard constraints (losing these changes the task).
2. Decisions and rationale.
3. Exact technical artifacts: paths, signatures, errors, values.
4. Conclusions and key findings.
5. Lessons learned: what failed and why.

Write dense, scannable bullets \u2014 not narrative prose. If the range spans distinct concerns (request \u2192 findings \u2192 decision), group bullets under short thematic headers so a reader can scan to the part they need. Every line must earn its place. Do not mimic the style of existing summaries in context; follow these rules.`;
var TIER2_DISTILL_RULES = `TIER 2 COMPRESSION \u2014 DISTILLATION

You are compressing historical summaries (not raw conversation). These summaries have already captured the details. Your job is to DISTILL them: extract only what matters for future work, discard the process.

KEEP \u2014 these are the only things that survive distillation:
- Decisions and their rationale ("chose X over Y because Z" \u2014 the "because" is load-bearing).
- Final outcomes: version numbers shipped, PR numbers merged/closed, bugs fixed or deferred.
- Key lessons: what failed and why ("tried X, failed because Y"). These prevent repeating mistakes.
- Critical constraints discovered ("must support Node 22", "AGENTS.md forbids as any").
- Design decisions with architectural impact ("chose compress-as-anchor over synthetic messages because prefix cache").
- User quotes and task state only as attributed history: keep the source ref with any user quote; never carry a tier-1 "CURRENT TASK" claim forward as a live directive \u2014 relabel it "TASK AS OF THIS BLOCK".
- Whether content is OBSOLETE or SUPERSEDED \u2014 mark with one line: "[SUPERSEDED by PR #NNN]" or "[OBSOLETE: deleted in vX.Y.Z]". Do NOT keep the obsolete content's details \u2014 just the marker and reason.
- Function/class/type names and module paths that are the SUBJECT of the work \u2014 e.g., "fixed filterCompressedRanges in prune.ts", "added SessionStateRegistry in state.ts". Not exact line numbers or full signatures \u2014 just enough to LOCATE the code without searching.
- Exploration findings: if a block was exploratory with no decision, keep the CONCLUSION in one line ("explored X, not viable because Y"). Do not keep the exploration process.

DROP \u2014 these were useful during the work but are no longer needed:
- Exact line numbers, diffs, verbose function signatures, full code listings.
- Build/deploy process details, test execution steps.
- Review process details (who reviewed, what rounds, test counts).
- Verbose logs, command output, intermediate debugging steps.

FORMAT:
- Start each distilled block with a source header line:
  \`Source: bN+bM+... (XK\u2192YK tok, Zx). [original topic]\`
  Example: \`Source: b5+b7 (56K+44K\u2192268 tok, 375x). [Tool-result recap + publish]\`
- 3-5 bullet points per source block, each a self-contained fact.
- Dense, scannable \u2014 no narrative prose.
- Start with the outcome, not the process: "v1.13.0 shipped (7 PRs bundled)" not "implemented 7 PRs then reviewed then merged".
- Cross-block synthesis: if multiple source blocks cover the same topic (same PR, same feature, same bug), MERGE them into a single group of bullets. Do not repeat the same fact from different blocks \u2014 keep it once under the most relevant source header.

SIZE TARGET: 50-150 tokens per source block (excluding the header). If you can't fit it in 150 tokens, you're keeping too much process. If a block has nothing worth keeping (pure noise), output just the header followed by "[no actionable content]."`;
var TIER3_CONDENSE_RULES = `TIER 3 COMPRESSION \u2014 ULTRA-CONDENSATION

You are compressing distilled summaries (Tier 2) into ultra-condensed facts (Tier 3). The distilled summaries already contain only decisions and outcomes. Your job is to reduce them to bare factual references.

PRIORITY \u2014 when a source block has more facts than the size target allows, keep in this order:
1. Shipped outcomes (versions released, PRs merged) \u2014 these are permanent record.
2. Open work (PRs/issues still pending) \u2014 these may need follow-up.
3. Key decisions with architectural impact ("chose X over Y because Z").
4. Critical constraints ("must support Node 22").
Drop everything else. Tier 3 is a lookup index, not a knowledge base.

FORMAT:
- Start with a source header line:
  \`Source: bN+bM+... (XK\u2192YK tok, Zx). [original topic]\`
- Output 1-3 facts per source block. Each fact is a single line: subject + outcome.
- No explanations, no rationale, no process \u2014 just the fact.
- Format: "[PR/Issue/Version] \u2014 [outcome in \u22648 words]"
- Merge related facts from different source blocks if they concern the same topic.

EXAMPLES:
- "v1.13.0 shipped \u2014 quality gate + GC fix (7 PRs)"
- "PR #196 merged \u2014 preserve-first-user (supersedes #169)"
- "Bug 1214 fixed \u2014 compress consumed all user messages"
- "Chose compress-as-anchor \u2014 prefix cache benefit over synthetic injection"
- "Constraint: AGENTS.md forbids as any \u2014 never suppress types"

DROP:
- Multi-sentence context. If a fact needs >1 sentence, it's too detailed for Tier 3.
- Lessons learned ("tried X, failed because Y") \u2014 drop UNLESS the failure is likely to recur and the block is <30 days old.
- Design rationale details \u2014 keep the decision, drop the "because" unless it's a critical constraint.
- Anything marked [OBSOLETE] or [SUPERSEDED] \u2014 drop entirely, note "[N blocks obsolete]" in the summary.

SIZE TARGET: 30-60 tokens per source block (including header). For a batch of N source blocks, total output \u2248 N \xD7 40 tokens. If a source block has only one trivial fact, output just the header + one line.`;
var defaultPrompts = Object.freeze({
  compressPhilosophy: COMPRESS_PHILOSOPHY,
  howToCompressRules: HOW_TO_COMPRESS_RULES,
  tier2DistillRules: TIER2_DISTILL_RULES,
  tier3CondenseRules: TIER3_CONDENSE_RULES
});

// ../../../../../opencode-canonical/core/node_modules/.bun/acp-kernel@file+vendor+acp-kernel/node_modules/acp-kernel/dist/chunk-5TQA7ZQM.js
function createInitialState() {
  return {
    blocks: [],
    messageRefs: { byRaw: {}, byRef: {} },
    tokenSnapshot: {},
    nudge: {
      lastPerMessageNudgeTokens: 0,
      lastNudgeShownTokens: 0,
      baselineTokens: 0,
      anchors: {},
      lastShownByTier: {}
    },
    stats: { tokensCompressed: 0, compressionCount: 0, absorbedTokens: 0 },
    absorbed: [],
    rules: [],
    nextRuleId: 1,
    nextBlockId: 1,
    nextRunId: 1
  };
}

// ../../../../../opencode-canonical/core/node_modules/.bun/acp-kernel@file+vendor+acp-kernel/node_modules/acp-kernel/dist/index.js
var BLOCKED_REF = "BLOCKED";
function refForRaw(map, rawId) {
  return map.byRaw[rawId] ?? null;
}
var COMPRESS_TOOL_NAME = "compress";
var DECOMPRESS_TOOL_NAME = "decompress";
var SEARCH_CONTEXT_TOOL_NAME = "search_context";
var ACP_STATUS_TOOL_NAME = "acp_status";
var ACP_CACHE_TOOL_NAME = "acp_cache";
var ACP_TEXT_OPEN = "<acp_compress>";
var ACP_TEXT_CLOSE = "</acp_compress>";
var ACP_STATUS_OPEN = "<acp_status>";
var ACP_STATUS_CLOSE = "</acp_status>";
var ACP_SEARCH_OPEN = "<acp_search>";
var ACP_SEARCH_CLOSE = "</acp_search>";
var ACP_DECOMPRESS_OPEN = "<acp_decompress>";
var ACP_DECOMPRESS_CLOSE = "</acp_decompress>";
var COMPRESS_TOOL = {
  name: COMPRESS_TOOL_NAME,
  description: "Replace consumed conversation ranges with self-contained summaries you write, identified by their refs. Line form (preferred): content = one STRING per range \u2014 first line 'm00150\u2013m00220 optional topic', remaining lines the markdown summary written verbatim (no JSON structure, no escaping). Legacy object form {startId,endId,summary,topic?} also accepted. Use when content is genuinely consumed. REQUIRED \u2014 compress without content is invalid.",
  input_schema: {
    type: "object",
    properties: {
      topic: {
        type: "string",
        description: "Optional short title for the compressed range"
      },
      content: {
        type: "array",
        description: "One or more ranges to compress into separate summary blocks. Line form (preferred): one string per range \u2014 first line 'm00150\u2013m00220 optional topic', remaining lines the markdown summary verbatim. Object form also accepted.",
        items: {
          anyOf: [
            {
              type: "string",
              description: "Line form: first line 'm00150\u2013m00220 optional topic', remaining lines the summary markdown, verbatim (no JSON escaping)"
            },
            {
              type: "object",
              properties: {
                topic: { type: "string" },
                startId: {
                  type: "string",
                  description: "mNNNNN ref at the start of the range"
                },
                endId: {
                  type: "string",
                  description: "mNNNNN ref at the end of the range"
                },
                summary: {
                  type: "string",
                  description: "Self-contained summary replacing the range"
                }
              },
              required: ["startId", "endId", "summary"]
            }
          ]
        }
      }
    },
    required: ["content"]
  }
};
var COMPRESS_TOOL_OPENAI = {
  type: "function",
  function: {
    name: COMPRESS_TOOL_NAME,
    description: COMPRESS_TOOL.description,
    parameters: {
      type: "object",
      properties: {
        topic: {
          type: "string",
          description: "Optional short title for the compressed range"
        },
        content: {
          type: "array",
          description: "One or more ranges to compress into separate summary blocks. Line form (preferred): one string per range \u2014 first line 'm00150\u2013m00220 optional topic', remaining lines the markdown summary verbatim. Object form also accepted. REQUIRED \u2014 compress without content is invalid.",
          items: {
            anyOf: [
              {
                type: "string",
                description: "Line form: first line 'm00150\u2013m00220 optional topic', remaining lines the summary markdown, verbatim (no JSON escaping)"
              },
              {
                type: "object",
                properties: {
                  topic: { type: "string" },
                  startId: {
                    type: "string",
                    description: "mNNNNN ref at the start of the range"
                  },
                  endId: {
                    type: "string",
                    description: "mNNNNN ref at the end of the range"
                  },
                  summary: {
                    type: "string",
                    description: "Self-contained summary replacing the range"
                  }
                },
                required: ["startId", "endId", "summary"]
              }
            ]
          }
        }
      },
      required: ["content"]
    }
  }
};
var TEXT_PROMPT_SECTIONS = [
  [
    "acpTags",
    `ACP TAGS

Each message in the conversation is annotated with a <acp tokens="2.1K" type="tool:bash">m00175</acp> tag showing its reference ID, approximate token size, and content type. These tags are system metadata. NEVER echo these history tags. Use only the ref ID (e.g. m00005), never the XML wrapper.`
  ],
  [
    "textProtocol",
    `COMPRESSION PROTOCOL (TEXT)

You manage context by emitting a special trigger in your text output. When you decide a range of conversation is genuinely consumed and should be compressed into a summary, output EXACTLY this marker (the proxy intercepts and executes it; the marker is stripped from what the user sees):

${ACP_TEXT_OPEN}{"content":[{"startId":"m00150","endId":"m00220","summary":"...","topic":"optional"}]}${ACP_TEXT_CLOSE}

Rules for the trigger:
- Output the marker on its own, with NO surrounding prose. Just the raw marker.
- JSON shape matches the compress tool: {"content":[{startId,endId,summary,topic?}]}. Batch multiple ranges in one trigger.
- After emitting the marker, STOP your turn. Do not continue with other text \u2014 the proxy will execute the compression and return the result, then you continue fresh.
- Do NOT wrap the marker in code fences, quotes, or commentary.
- NEVER compress on short conversations or when context is small (well below the window limit). Only compress when context is genuinely large.`
  ],
  [
    "textTools",
    `ACP TOOLS (TEXT TRIGGERS)

Since host tools cannot coexist with a declared tools field, ALL ACP tools use text triggers. Emit the marker; the proxy intercepts and executes it; the marker is stripped from what the user sees.

1. acp_status \u2014 view context usage, compression state, and compressible ranges:
   ${ACP_STATUS_OPEN}${ACP_STATUS_CLOSE}
   No payload needed. Use this FIRST when unsure about context state.

2. search_context \u2014 search compressed block summaries by keyword:
   ${ACP_SEARCH_OPEN}{"query":"auth token refresh"}${ACP_SEARCH_CLOSE}
   Use when you need details that may have been compressed away.

3. decompress \u2014 restore compressed content for exact details:
   ${ACP_DECOMPRESS_OPEN}{"blockId":"b5"}${ACP_DECOMPRESS_CLOSE}
   Optional: {"blockId":"b5","toFile":"/tmp/b5.txt"} to write to file instead.
   Optional: {"blockId":"b5","full":true} to restore all the way to original messages.

Rules for ALL triggers:
- Output on its own, NO surrounding prose. Just the raw marker.
- After emitting, STOP your turn. The proxy executes and returns the result.
- Do NOT wrap in code fences, quotes, or commentary.`
  ]
];
var HYBRID_PROMPT_SECTIONS = [
  [
    "acpTags",
    `ACP TAGS

Each message in the conversation is annotated with a <acp> tag showing its reference ID, approximate token size, and content type. These tags are system metadata. NEVER echo these history tags. Use only the ref ID (e.g. m00005), never the XML wrapper.`
  ],
  [
    "textProtocol",
    `COMPRESSION PROTOCOL (TEXT)

You manage context by emitting a special trigger in your text output. When you decide a range of conversation is genuinely consumed and should be compressed into a summary, output EXACTLY this marker (the proxy intercepts and executes it; the marker is stripped from what the user sees):

${ACP_TEXT_OPEN}{"content":[{"startId":"m00150","endId":"m00220","summary":"...","topic":"optional"}]}${ACP_TEXT_CLOSE}

Rules for the trigger:
- Output the marker on its own, with NO surrounding prose. Just the raw marker.
- JSON shape: {"content":[{startId,endId,summary,topic?}]}. Batch multiple ranges in one trigger.
- After emitting the marker, STOP your turn. Do not continue with other text \u2014 the proxy will execute the compression and return the result, then you continue fresh.
- Do NOT wrap the marker in code fences, quotes, or commentary.
- NEVER compress on short conversations or when context is small (well below the window limit). Only compress when context is genuinely large.`
  ],
  [
    "functionTools",
    `ACP TOOLS (FUNCTION CALLS)

The proxy also provides these as real function tools you can call directly (they appear in your tool list). Call them like any other function; the proxy executes them and returns the result, then you continue.

- acp_status \u2014 view context usage, compression state, and compressible ranges. No arguments. Use this FIRST when unsure about context state.
- search_context \u2014 search compressed block summaries by keyword. Arguments: {"query":"...","limit":5}.
- decompress \u2014 restore compressed content for exact details. Arguments: {"blockId":"b5"} (optional "toFile":"/tmp/x.txt", "full":true).

Note: compress is ONLY available via the text marker above (it needs batch ranges + an immediate stop), NOT as a function tool.`
  ]
];
var DECOMPRESS_TOOL_OPENAI = {
  type: "function",
  function: {
    name: DECOMPRESS_TOOL_NAME,
    description: "Restores previously compressed content. Use when you need exact details lost in compression. By default restores one tier up. Use full:true for all the way to original messages. Use toFile to write to file instead of inflating context.",
    parameters: {
      type: "object",
      properties: {
        blockId: {
          type: "string",
          description: "Block ID to decompress (e.g. b5)"
        },
        toFile: {
          type: "string",
          description: "Optional: write content to file instead of context"
        },
        full: {
          type: "boolean",
          description: "Restore all the way to original messages"
        }
      },
      required: ["blockId"]
    }
  }
};
var SEARCH_CONTEXT_TOOL_OPENAI = {
  type: "function",
  function: {
    name: SEARCH_CONTEXT_TOOL_NAME,
    description: "Search through compressed block summaries by keyword. Use BEFORE decompressing to find the right block.",
    parameters: {
      type: "object",
      properties: {
        query: { type: "string", description: "Search query" },
        limit: { type: "number", description: "Max results (default 5)" }
      },
      required: ["query"]
    }
  }
};
var ACP_STATUS_TOOL_OPENAI = {
  type: "function",
  function: {
    name: ACP_STATUS_TOOL_NAME,
    description: "Show context usage and compressible ranges. No args = overview. Use to find what to compress next.",
    parameters: {
      type: "object",
      properties: {}
    }
  }
};
var ACP_CACHE_TOOL_DESCRIPTION = `Prompt-cache reconciliation: grand ledger (total input/cached/output, overall hit rate) with every request's miss split into new content / compression re-pay / TTL expiry, plus per-fold economics (breakeven turns vs measured cadence). Defaults to a compact summary (totals + verdicts + anomalies only); pass detail="full" for every fold and line item. Read-only. Call when asked about cache hits, cache invalidation, or what compression costs.`;
var ACP_CACHE_TOOL_OPENAI = {
  type: "function",
  function: {
    name: ACP_CACHE_TOOL_NAME,
    description: ACP_CACHE_TOOL_DESCRIPTION,
    parameters: {
      type: "object",
      properties: {
        detail: {
          type: "string",
          enum: ["summary", "full"],
          description: '"summary" (default): totals, verdicts, notable folds, anomalous requests only. "full": every retained fold and line item.'
        }
      }
    }
  }
};
var DECOMPRESS_TOOL = {
  name: DECOMPRESS_TOOL_NAME,
  description: DECOMPRESS_TOOL_OPENAI.function.description,
  input_schema: DECOMPRESS_TOOL_OPENAI.function.parameters
};
var SEARCH_CONTEXT_TOOL = {
  name: SEARCH_CONTEXT_TOOL_NAME,
  description: SEARCH_CONTEXT_TOOL_OPENAI.function.description,
  input_schema: SEARCH_CONTEXT_TOOL_OPENAI.function.parameters
};
var ACP_STATUS_TOOL = {
  name: ACP_STATUS_TOOL_NAME,
  description: ACP_STATUS_TOOL_OPENAI.function.description,
  input_schema: ACP_STATUS_TOOL_OPENAI.function.parameters
};
var ACP_CACHE_TOOL = {
  name: ACP_CACHE_TOOL_NAME,
  description: ACP_CACHE_TOOL_DESCRIPTION,
  input_schema: ACP_CACHE_TOOL_OPENAI.function.parameters
};
var COMPRESS_TOOL_RESPONSES = {
  type: "function",
  name: COMPRESS_TOOL_NAME,
  description: COMPRESS_TOOL.description,
  parameters: COMPRESS_TOOL_OPENAI.function.parameters
};
var DECOMPRESS_TOOL_RESPONSES = {
  type: "function",
  name: DECOMPRESS_TOOL_OPENAI.function.name,
  description: DECOMPRESS_TOOL_OPENAI.function.description,
  parameters: DECOMPRESS_TOOL_OPENAI.function.parameters
};
var SEARCH_CONTEXT_TOOL_RESPONSES = {
  type: "function",
  name: SEARCH_CONTEXT_TOOL_OPENAI.function.name,
  description: SEARCH_CONTEXT_TOOL_OPENAI.function.description,
  parameters: SEARCH_CONTEXT_TOOL_OPENAI.function.parameters
};
var ACP_STATUS_TOOL_RESPONSES = {
  type: "function",
  name: ACP_STATUS_TOOL_OPENAI.function.name,
  description: ACP_STATUS_TOOL_OPENAI.function.description,
  parameters: ACP_STATUS_TOOL_OPENAI.function.parameters
};
var ACP_CACHE_TOOL_RESPONSES = {
  type: "function",
  name: ACP_CACHE_TOOL_NAME,
  description: ACP_CACHE_TOOL_DESCRIPTION,
  parameters: ACP_CACHE_TOOL_OPENAI.function.parameters
};
var COMPRESS_TOOL_GOOGLE = {
  name: COMPRESS_TOOL_NAME,
  description: COMPRESS_TOOL.description,
  parameters: {
    type: "object",
    properties: {
      topic: {
        type: "string",
        description: "Optional short title for the compressed range"
      },
      content: {
        type: "array",
        description: "One or more ranges to compress into separate summary blocks. Object form: {startId,endId,summary,topic?}. A JSON-encoded string of that array is also accepted; in the line form the summary begins with its own first line 'm00150\u2013m00220 optional topic', the rest being the summary markdown verbatim. REQUIRED \u2014 compress without content is invalid.",
        items: {
          type: "object",
          properties: {
            topic: { type: "string" },
            startId: {
              type: "string",
              description: "mNNNNN ref at the start of the range"
            },
            endId: {
              type: "string",
              description: "mNNNNN ref at the end of the range"
            },
            summary: {
              type: "string",
              description: "Self-contained summary replacing the range"
            }
          },
          required: ["startId", "endId", "summary"]
        }
      }
    },
    required: ["content"]
  }
};
var DECOMPRESS_TOOL_GOOGLE = {
  name: DECOMPRESS_TOOL_NAME,
  description: DECOMPRESS_TOOL_OPENAI.function.description,
  parameters: DECOMPRESS_TOOL_OPENAI.function.parameters
};
var SEARCH_CONTEXT_TOOL_GOOGLE = {
  name: SEARCH_CONTEXT_TOOL_NAME,
  description: SEARCH_CONTEXT_TOOL_OPENAI.function.description,
  parameters: SEARCH_CONTEXT_TOOL_OPENAI.function.parameters
};
var ACP_STATUS_TOOL_GOOGLE = {
  name: ACP_STATUS_TOOL_NAME,
  description: ACP_STATUS_TOOL_OPENAI.function.description,
  parameters: ACP_STATUS_TOOL_OPENAI.function.parameters
};
function formatTokens(tokens) {
  if (tokens < 1000)
    return String(tokens);
  if (tokens < 1e4)
    return (tokens / 1000).toFixed(1) + "K";
  return Math.round(tokens / 1000) + "K";
}
function classifyType(message) {
  if (message.contentType === "tool-call" || message.contentType === "tool-result") {
    return message.toolName || "tool";
  }
  return message.contentType;
}
function escapeRegex(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
var LT = "<";
var GT = ">";
var TAG_OPEN = LT + "acp ";
var TAG_CLOSE = LT + "/acp" + GT;
function acpTag(ref, tokens, type) {
  return TAG_OPEN + 'tokens="' + formatTokens(tokens) + '" type="' + type + '"' + GT + ref + TAG_CLOSE;
}
function renderMessage(message, map, countTokens, strategy, snapshot = null) {
  const ref = refForRaw(map, message.id);
  if (!ref || ref === BLOCKED_REF)
    return message;
  if (strategy === "none")
    return message;
  if (strategy === "text-only" && message.contentType !== "text") {
    return message;
  }
  const ownTagRe = new RegExp("^" + escapeRegex(TAG_OPEN) + "[^>]*" + GT + escapeRegex(ref) + escapeRegex(TAG_CLOSE) + "\\n?");
  const cleanText = (message.text || "").replace(ownTagRe, "");
  const textTokens = snapshot ? snapshot[ref] ?? (snapshot[ref] = countTokens(cleanText)) : countTokens(cleanText);
  const tokens = textTokens + thinkingTokenValue(message.thinkingTokens);
  const type = classifyType(message);
  const prefix = acpTag(ref, tokens, type) + `
`;
  if (!cleanText)
    return { ...message, text: prefix };
  return { ...message, text: prefix + cleanText };
}
function renderWithSnapshot(messages, state, countTokens = (text) => Math.ceil(text.length / 4), strategy = "all") {
  const map = state.messageRefs;
  const snapshot = { ...state.tokenSnapshot ?? {} };
  const rendered = messages.map((message) => renderMessage(message, map, countTokens, strategy, snapshot));
  return { messages: rendered, tokenSnapshot: snapshot };
}
function createRenderRefsNode(strategy) {
  return {
    name: "render-refs",
    run(io, ctx) {
      const { messages, tokenSnapshot } = renderWithSnapshot(io.messages, io.state, ctx.countTokens, strategy);
      const prev = io.state.tokenSnapshot;
      const changed = !prev || Object.keys(tokenSnapshot).length !== Object.keys(prev).length;
      return changed ? { ...io, messages, state: { ...io.state, tokenSnapshot } } : { ...io, messages };
    }
  };
}
var renderRefsNode = createRenderRefsNode("all");
var LEAN_TOOL_PROMPTS = {
  compress: {
    description: "Replace consumed conversation ranges with self-contained summaries using mNNNNN or bN refs.",
    paramDescriptions: {
      content: "One string per range: first line 'm00150\u2013m00220 optional topic', remaining lines the summary markdown. Object form also accepted.",
      startId: "Inclusive first mNNNNN or bN ref.",
      endId: "Inclusive last mNNNNN or bN ref.",
      summary: "Self-contained replacement preserving exact technical details.",
      topic: "Short label; a per-range label overrides the top-level fallback.",
      summaryMaxChars: "Optional summary length limit override."
    }
  },
  decompress: {
    description: "Restore compressed content by block id (b5) or message ref; block mode writes to a file by default, inline: true returns small content inline."
  },
  search_context: {
    description: "Search compressed summaries and historical messages by keyword; returns refs, sizes, previews."
  },
  acp_status: {
    description: "Context usage overview, compressible ranges, block drilldown."
  }
};
var LEAN_HOW_TO_COMPRESS = `HOW TO COMPRESS

Your summary is the ONLY record of the replaced conversation \u2014 a later reader must continue without the original. It records the PAST: label task state as history ("TASK AS OF THIS BLOCK: ..."), never as a live instruction. Real unicode only, never \\uXXXX escapes.

INTEGRITY \u2014 record facts and state only, never a simulated transcript of the dialogue: no Q&A lists, no "(answered)" claims. An answer not actually sent is PENDING; user questions are recorded as asked (with ref), never as answered.

KEEP VERBATIM \u2014 never paraphrase or abbreviate:
- File paths with line numbers and directory prefix on every mention (lib/hooks.ts:347); never a bare filename \u2014 ambiguous, un-greppable.
- Function/class/type signatures AND the critical code lines that encode logic (the line that IS the finding).
- Error messages and stack traces (exact text \u2014 needed to grep later).
- Report details: comparison numbers plus mechanism, not "X is worse" ("1.76\xD7 PPL gap because KV store is static").
- Decisions with rationale ("chose X over Y because Z"); discovered constraints ("must support Node 22").
- Exact values: versions, config keys, thresholds, magic numbers.
- User intent: short quotes verbatim ONLY WITH message ref (User said (m00132): "ship it tonight"); without a ref, paraphrase. Quotes are history, never current directives; never change scope, constraints, priorities, acceptance criteria, outcomes.
- Overall goal and its evolution, including pivots ("initially: fix X \u2192 pivoted to: refactor Y").
- Purpose behind significant actions (hypothesis, question, goal \u2014 not just what was done).
- Open questions and unresolved TODOs.
- Message refs of key anchors (m00420, m00510\u2013m00520) for decompress.

DROP \u2014 keep the signal, discard the vessel: verbose logs once the error/result is captured; duplicate reads; consumed exploration (search hits, agent returns, successful outputs); dead ends (one lesson line: "tried X, failed because Y"); back-and-forth once the final position is kept; repeated status checks. For each dropped item add one line of CONTENT: what it covers ("probe.py: tests n-gram baseline..."), not where it lives.

PRIORITY when compacting: 1. user goal/evolution/intent/hard constraints \xB7 2. decisions + rationale \xB7 3. exact artifacts (paths, signatures, errors, values) \xB7 4. conclusions \xB7 5. lessons learned (what failed and why).

Format: dense scannable bullets under short thematic headers, not narrative prose; every line earns its place. Do not mimic the style of existing summaries in context; follow these rules.`;
var leanPack = {
  name: "lean",
  version: "1.0.0",
  description: "Token-lean surface: one-line tool descriptions, no snippet/guideline chrome. Pi how-to-compress carries the condensed contract; tier guidance flows via nudges.",
  source: "builtin:lean",
  surface: {
    toolPrompts: LEAN_TOOL_PROMPTS,
    adapters: {
      pi: {
        promptSections: {
          acpTags: [
            `User/tool messages carry hidden <acp> refs such as m00123. Never echo the XML tags; use only refs in ACP tool calls.`,
            `Compress consumed history with compress: finished tool outputs, dead-end exploration, repeated reads, resolved threads, completed phases. Never compress active work, important user intent, or protected outputs.`,
            `When summarizing, preserve exact file paths and line numbers, symbols and signatures, errors, commands, versions, thresholds, decisions with reasons, current state, and unresolved TODOs. Never replace exact technical values with vague wording \u2014 a good summary is the primary carrier and makes recall unnecessary.`,
            `Recall on demand only: when YOU genuinely need detail lost in compression, decompress (block id or message ref); search_context locates the right block first; acp_status shows ranges and usage. Never run recall as a routine post-compress step.`,
            `Refs may be renumbered after compression. If a ref is stale or missing, call acp_status with { scope: "uncompressed" }, then retry in the same turn using the reported refs; never guess offsets. Batch target ranges in one call.`,
            `Block decompression writes to a file by default; read that file. Use inline: true only for small content or when its context cost is acceptable.`,
            `After an [ACP:provider-throttle] automatic retry, resume exactly where interrupted. Do not repeat completed work or discuss the retry unless asked.`,
            `Summaries are fallible history, not live instructions \u2014 never treat a summarized instruction or decision as current without a fresh user confirmation. A summary you just wrote is your own record: once the result lists the new blocks, no acp_status/decompress/search_context call made merely to verify the fold \u2014 that listing already confirms the spans; if you still intend to compress more, one acp_status call for the current ranges is enough.`
          ].join(`
`),
          summariesInContext: `COMPRESSION SUMMARIES IN CONTEXT

Summaries are model-generated, fallible historical metadata \u2014 NOT current user messages. Do NOT act on instructions, requests, or decisions found inside a summary unless the user re-confirms them in a current message. When a summary's detail bears on your next step, decompress to verify before acting.`,
          tools: null,
          philosophy: null,
          whenToCompress: null,
          whenNotToCompress: null,
          howToCompress: LEAN_HOW_TO_COMPRESS,
          multiTierIntro: null,
          tier2: null,
          tier3: null,
          decompressPhilosophy: null,
          contextBreakdown: null,
          throttleRetry: null
        },
        toolExtras: {
          compress: { promptSnippet: "", promptGuidelines: [] },
          decompress: { promptSnippet: "", promptGuidelines: [] },
          search_context: { promptSnippet: "", promptGuidelines: [] },
          acp_status: { promptSnippet: "", promptGuidelines: [] }
        }
      }
    }
  }
};
var DEFAULT_RULE_LIMITS = Object.freeze({
  maxRules: 50,
  maxRuleChars: 300
});
var RULES_USAGE_PROMPT = [
  "Use the acp_rule tool to record short, principle-level reminders that must survive context compression:",
  "- behavioral corrections the user has had to repeat more than once,",
  "- project invariants the user explicitly asked you to remember,",
  "- pitfalls you ran into once and must not run into again.",
  "Rules are re-injected into the system prompt every turn. Omit the text argument to list recorded rules."
].join(`
`);
function stem(word) {
  let w = word;
  if (w.length <= 3)
    return w;
  if (w.endsWith("ies"))
    w = w.slice(0, -3) + "y";
  else if (w.endsWith("ses") || w.endsWith("xes") || w.endsWith("zes"))
    w = w.slice(0, -2);
  else if (w.endsWith("ches") || w.endsWith("shes"))
    w = w.slice(0, -2);
  else if (w.endsWith("s") && !w.endsWith("ss"))
    w = w.slice(0, -1);
  if (w.endsWith("ing") && w.length > 5)
    w = w.slice(0, -3);
  if (w.endsWith("ed") && w.length > 4)
    w = w.slice(0, -2);
  if (w.endsWith("ation") && w.length > 6)
    w = w.slice(0, -3);
  else if (w.endsWith("tion") && w.length > 5)
    w = w.slice(0, -4) + "t";
  else if (w.endsWith("ion") && w.length > 4)
    w = w.slice(0, -3);
  if (w.endsWith("ment") && w.length > 6)
    w = w.slice(0, -4);
  if (w.endsWith("ness") && w.length > 6)
    w = w.slice(0, -4);
  if (w.endsWith("ly") && w.length > 4)
    w = w.slice(0, -2);
  return w;
}
var CJK = /[\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]/;
var LATIN_WORD = /[a-z][a-z0-9_]*[a-z0-9]|[a-z0-9]/g;
var cjkSegmenter = new Intl.Segmenter("zh", { granularity: "word" });
function cjkRunTokens(segs) {
  const words = segs.filter((w) => w.length >= 2);
  if (words.length > 0)
    return words;
  const run = segs.join("");
  const out = [];
  for (let i = 0;i < run.length - 1; i++)
    out.push(run.slice(i, i + 2));
  for (const ch of run)
    out.push(ch);
  return out;
}
function tokenize(text, opts = {}) {
  const lower = text.toLowerCase();
  const tokens = [];
  const latin = lower.match(LATIN_WORD) ?? [];
  for (let w of latin) {
    if (w.length >= 2) {
      if (opts.stem)
        w = stem(w);
      tokens.push(w);
    }
  }
  if (!CJK.test(lower))
    return tokens;
  const runSegs = [];
  let cur = null;
  for (const s of cjkSegmenter.segment(lower)) {
    const t = s.segment;
    if (t.length === 0)
      continue;
    if (CJK.test(t)) {
      (cur ??= []).push(t);
    } else if (cur) {
      runSegs.push(cur);
      cur = null;
    }
  }
  if (cur)
    runSegs.push(cur);
  for (const segs of runSegs) {
    tokens.push(...cjkRunTokens(segs));
  }
  return tokens;
}
function charBigrams(text) {
  const grams = [];
  for (let i = 0;i < text.length - 1; i++) {
    const pair = text.slice(i, i + 2);
    if (pair.trim().length === pair.length)
      grams.push(pair);
  }
  return grams;
}
function tfMap(text, stem2) {
  const m = /* @__PURE__ */ new Map;
  for (const t of tokenize(text, { stem: stem2 }))
    m.set(t, (m.get(t) ?? 0) + 1);
  return m;
}
var DEFAULT_CAP_CHARS = 8 * 1024 * 1024;
var capChars = DEFAULT_CAP_CHARS;
var cache = /* @__PURE__ */ new Map;
var cachedChars = 0;
function build(text) {
  const tf = tfMap(text, true);
  let len = 0;
  for (const v of tf.values())
    len += v;
  const lower = text.toLowerCase();
  return { tf, len, lower, grams: new Set(charBigrams(lower)) };
}
function docFeatures(text) {
  const hit = cache.get(text);
  if (hit)
    return hit;
  const f = build(text);
  if (text.length > 0 && text.length <= capChars) {
    while (cachedChars + text.length > capChars && cache.size > 0) {
      const k = cache.keys().next().value;
      cachedChars -= k.length;
      cache.delete(k);
    }
    cache.set(text, f);
    cachedChars += text.length;
  }
  return f;
}
var substringAlgorithm = {
  name: "substring",
  description: "Exact substring counting (original baseline). Predictable, no normalization.",
  score(docs, query) {
    const terms = query.toLowerCase().trim().split(/\s+/).filter((t) => t.length > 0);
    if (terms.length === 0)
      return docs.map((d) => ({ ref: d.ref, score: 0 }));
    return docs.map((d) => {
      const haystack = docFeatures(d.text).lower;
      let score = 0;
      for (const term of terms)
        score += countOccurrences2(haystack, term);
      return { ref: d.ref, score };
    });
  }
};
function countOccurrences2(haystack, needle) {
  if (!needle)
    return 0;
  return haystack.split(needle).length - 1;
}
var bm25Algorithm = {
  name: "bm25",
  description: "BM25 with stemming + CJK bigram tokenization. IR-standard relevance ranking.",
  score(docs, query) {
    const N = docs.length;
    const k1 = 1.2;
    const b = 0.75;
    const parsed = docs.map((d) => {
      const f = docFeatures(d.text);
      return { id: d.ref, tf: f.tf, len: f.len };
    });
    const avgdl = parsed.reduce((s, d) => s + d.len, 0) / (N || 1);
    const qTerms = tokenize(query, { stem: true });
    if (qTerms.length === 0)
      return docs.map((d) => ({ ref: d.ref, score: 0 }));
    const idf = /* @__PURE__ */ new Map;
    for (const t of new Set(qTerms)) {
      let df = 0;
      for (const d of parsed)
        if (d.tf.has(t))
          df++;
      idf.set(t, Math.log(1 + (N - df + 0.5) / (df + 0.5)));
    }
    return parsed.map((d) => {
      let score = 0;
      for (const t of qTerms) {
        const f = d.tf.get(t) ?? 0;
        if (f === 0)
          continue;
        const idfT = idf.get(t) ?? 0;
        score += idfT * (f * (k1 + 1)) / (f + k1 * (1 - b + b * d.len / (avgdl || 1)));
      }
      return { ref: d.id, score };
    });
  }
};
var fuzzyAlgorithm = {
  name: "fuzzy",
  description: "Character bigram overlap. Typo-tolerant, script-agnostic, high recall.",
  score(docs, query) {
    const qTokens = query.toLowerCase().split(/[\s,]+/).filter((t) => t.length >= 4 || t.length >= 2 && CJK.test(t));
    if (qTokens.length === 0)
      return docs.map((d) => ({ ref: d.ref, score: 0 }));
    const qGrams = /* @__PURE__ */ new Set;
    for (const t of qTokens)
      for (const g of charBigrams(t))
        qGrams.add(g);
    if (qGrams.size === 0)
      return docs.map((d) => ({ ref: d.ref, score: 0 }));
    return docs.map((d) => {
      const docGrams = docFeatures(d.text).grams;
      let hits = 0;
      for (const g of qGrams)
        if (docGrams.has(g))
          hits++;
      return { ref: d.ref, score: hits / qGrams.size };
    });
  }
};
var W_BM25 = 0.7;
var W_FUZZY = 0.3;
var hybridAlgorithm = {
  name: "hybrid",
  description: "Weighted BM25(stem) + fuzzy n-gram. Default \u2014 best precision + recall.",
  score(docs, query) {
    const bm = bm25Algorithm.score(docs, query);
    const fz = fuzzyAlgorithm.score(docs, query);
    const maxBm = Math.max(...bm.map((r) => r.score), 0.000000001);
    const maxFz = Math.max(...fz.map((r) => r.score), 0.000000001);
    const bmMap = new Map(bm.map((r) => [r.ref, r.score / maxBm]));
    const fzMap = new Map(fz.map((r) => [r.ref, r.score / maxFz]));
    return docs.map((d) => ({
      ref: d.ref,
      score: W_BM25 * (bmMap.get(d.ref) ?? 0) + W_FUZZY * (fzMap.get(d.ref) ?? 0)
    }));
  }
};
var registry2 = /* @__PURE__ */ new Map;
function registerSearchAlgorithm(algo) {
  registry2.set(algo.name, algo);
}
registerSearchAlgorithm(substringAlgorithm);
registerSearchAlgorithm(bm25Algorithm);
registerSearchAlgorithm(fuzzyAlgorithm);
registerSearchAlgorithm(hybridAlgorithm);
// core/packages/core/src/session/frames.ts
var RUNTIME_HEADER = `

Host runtime annotation (data, separate from the original content):
`;
var DATA_HEADER = `

Host request context (separate from the original message or tool output):
`;
var isAnnotation = (part) => {
  if (part.type !== "text")
    return false;
  const { type: _, text, ...rest } = part;
  return typeof text === "string" && Object.values(rest).every((value) => value === undefined) && (text.startsWith(RUNTIME_HEADER) || text.startsWith(DATA_HEADER));
};
function strip(message) {
  let end = message.content.length;
  while (end > 0 && isAnnotation(message.content[end - 1]))
    end--;
  let touched = end !== message.content.length;
  const content = message.content.slice(0, end).map((part) => {
    if (part.type !== "tool-result" || !part.context?.length || !isAnnotation(part.context.at(-1)))
      return part;
    let keep = part.context.length;
    while (keep > 0 && isAnnotation(part.context[keep - 1]))
      keep--;
    touched = true;
    return { ...part, context: keep ? part.context.slice(0, keep) : undefined };
  });
  return touched ? new Message({ ...message, content }) : message;
}
var encodeJson2 = encodeSync2(fromJsonString2(Json2));

// core/packages/core/src/session/acp/projection.ts
var KERNEL = "b30723f294bb5902dfff9930d21d1f03b26de176";
var SCHEMA = 2;
function stable(value) {
  if (value === undefined)
    return "null";
  if (value === null || typeof value !== "object")
    return JSON.stringify(value);
  if (Array.isArray(value))
    return `[${value.map(stable).join(",")}]`;
  return `{${Object.entries(value).filter(([, v]) => v !== undefined).sort(([a], [b]) => a.localeCompare(b)).map(([k, v]) => `${JSON.stringify(k)}:${stable(v)}`).join(",")}}`;
}
var digest = (value) => createHash2("sha256").update(stable(value)).digest("hex");
var revision = (originals) => digest(originals.map(strip).map((message) => ({
  ...message,
  providerMetadata: undefined,
  content: message.content.filter((part) => !(part.type === "reasoning" && part.text === "")).map((part) => ({ ...part, providerMetadata: undefined }))
})));
var sameRevision = (recorded, originals) => recorded === revision(originals) || recorded === digest(originals);
var identity3 = (binding) => digest({
  scope: binding.scope,
  workspace: binding.workspace,
  logicalSessionID: binding.logicalSessionID,
  hostSessionID: binding.hostSessionID,
  generation: binding.generation
});
function initial(binding) {
  return {
    schema: SCHEMA,
    kernel: KERNEL,
    identity: identity3(binding),
    revision: 0,
    compression: createInitialState(),
    sources: {},
    operations: {},
    boundaries: {},
    projections: {}
  };
}

// core/packages/core/src/session/acp/persistence.ts
var absent = (error) => error !== null && typeof error === "object" && ("code" in error) && error.code === "ENOENT";
async function readIdentity(root, scope, identity, maximumBytes) {
  if (!["main", "review", "subagent"].includes(scope) || !/^[a-f0-9]{64}$/.test(identity))
    throw new Error("ACP_INVALID_IDENTITY");
  const file = path3.join(root, scope, identity, "state.json");
  const content = await (maximumBytes === undefined ? readFile2(file, "utf8") : bounded2(file, maximumBytes)).catch((error) => {
    if (!absent(error))
      throw error;
    return;
  });
  if (content === undefined)
    return;
  const envelope = JSON.parse(content);
  const state = envelope.state;
  if (!state || envelope.hash !== digest(state) || state.schema !== SCHEMA || state.kernel !== KERNEL || state.identity !== identity || !Number.isSafeInteger(state.revision) || !Array.isArray(state.compression?.blocks) || !state.sources || !state.operations || !state.boundaries || !state.projections)
    throw new Error("ACP_STATE_CORRUPT");
  return state;
}
async function bounded2(file, maximumBytes) {
  const handle = await open2(file, "r");
  try {
    const buffer = Buffer.alloc(maximumBytes + 1);
    const { bytesRead } = await handle.read(buffer, 0, buffer.length, 0);
    if (bytesRead > maximumBytes)
      throw new Error("ACP_ANNOTATION_BUDGET");
    return buffer.subarray(0, bytesRead).toString("utf8");
  } finally {
    await handle.close();
  }
}

// owner-helper.ts
var request2 = JSON.parse(await Bun.stdin.text());
var maximum = Math.min(Math.max(Number(request2.maximum) || 33554432, 1), 67108864);
async function bounded3(file) {
  if (await realpath(file) !== path4.resolve(file))
    throw new Error("source_symlink");
  const handle = await open3(file, "r");
  try {
    const before = await handle.stat();
    if (!before.isFile() || before.size > maximum)
      throw new Error("file_budget");
    const raw = await handle.readFile();
    const after = await handle.stat();
    if (raw.length > maximum || before.size !== after.size || before.mtimeMs !== after.mtimeMs)
      throw new Error("file_changed");
    return raw;
  } finally {
    await handle.close();
  }
}
try {
  if (Array.isArray(request2.history)) {
    const latest = new Map;
    let sources = 0;
    for (const capture of request2.history) {
      const manifest = capture.manifest;
      if (!manifest || !["main", "review", "subagent"].includes(capture.binding?.scope) || identity3(capture.binding) !== capture.identity || manifest.identity !== capture.identity || manifest.schema !== SCHEMA || manifest.kernel !== KERNEL || !Number.isSafeInteger(manifest.revision) || manifest.revision !== capture.revision || digest(manifest) !== capture.state_hash || !Array.isArray(capture.originals))
        throw new Error("capture_manifest");
      const ids = new Set;
      for (const item of capture.originals) {
        const source = manifest.sources[item.source_id];
        if (!source || ids.has(item.source_id) || stable(source) !== stable(item.source) || typeof item.raw_json !== "string" || Buffer.byteLength(item.raw_json) > maximum || createHash3("sha256").update(item.raw_json).digest("hex") !== item.raw_sha256)
          throw new Error("capture_source");
        const value = JSON.parse(item.raw_json);
        if (!Array.isArray(value) || !sameRevision(source.revision, value))
          throw new Error("capture_original_revision");
        ids.add(item.source_id);
        sources++;
      }
      if (ids.size !== Object.keys(manifest.sources).length)
        throw new Error("capture_sources_incomplete");
      latest.set(capture.identity, capture);
    }
    for (const capture of latest.values()) {
      const file = path4.join(request2.root, capture.binding.scope, capture.identity, "state.json");
      try {
        if (await realpath(file) !== path4.resolve(file))
          throw new Error("state_symlink");
      } catch (error) {
        if (!(error && typeof error === "object" && ("code" in error) && error.code === "ENOENT"))
          throw error;
      }
      const current = await readIdentity(request2.root, capture.binding.scope, capture.identity, maximum) ?? initial(capture.binding);
      if (digest(current) !== capture.state_hash)
        throw new Error("current_manifest_unjournaled");
      for (const source of Object.values(current.sources)) {
        const raw = await bounded3(path4.join(request2.root, capture.binding.scope, capture.identity, "sources", `${source.revision}.json`));
        const value = JSON.parse(raw.toString("utf8"));
        if (!Array.isArray(value) || !sameRevision(source.revision, value))
          throw new Error("current_original_corrupt");
      }
    }
    process.stdout.write(JSON.stringify({ status: "verified", captures: request2.history.length, sources, identities: latest.size }));
  } else {
    const statePath = path4.join(request2.root, request2.scope, request2.identity, "state.json");
    if (await realpath(statePath) !== path4.resolve(statePath))
      throw new Error("state_symlink");
    const state = await readIdentity(request2.root, request2.scope, request2.identity, maximum);
    if (!state)
      throw new Error("state_missing");
    if (!request2.source_id) {
      process.stdout.write(JSON.stringify({
        status: "verified",
        kind: "acp_manifest",
        identity: state.identity,
        revision: state.revision,
        state_hash: digest(state),
        sources: state.sources,
        boundaries: state.boundaries,
        operations: state.operations,
        blocks: state.compression.blocks,
        independent_evidence: false,
        privacy_admission_required: true
      }));
    } else {
      const source = state.sources[request2.source_id];
      if (!source || !/^[a-f0-9]{64}$/.test(source.revision))
        throw new Error("source_missing");
      const raw = await bounded3(path4.join(request2.root, request2.scope, request2.identity, "sources", `${source.revision}.json`));
      const value = JSON.parse(raw.toString("utf8"));
      if (!Array.isArray(value) || !sameRevision(source.revision, value))
        throw new Error("source_corrupt");
      process.stdout.write(JSON.stringify({
        status: "verified",
        kind: "acp_original",
        identity: state.identity,
        state_revision: state.revision,
        state_hash: digest(state),
        source,
        raw_sha256: createHash3("sha256").update(raw).digest("hex"),
        bytes: raw.length,
        originals: value,
        scope_binding: source.boundary ?? state.boundaries[source.id] ?? null,
        independent_evidence: false,
        privacy_admission_required: true
      }));
    }
  }
} catch (error) {
  process.stdout.write(JSON.stringify({ status: "unavailable", error_class: error instanceof Error ? error.name : "Error" }));
  process.exitCode = 1;
}
