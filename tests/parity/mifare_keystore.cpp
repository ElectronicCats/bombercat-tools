// BomberCat — native self-check for the firmware's user Mifare key-store.
//
// Fase 1 of docs/PLAN_DICCIONARIO_USUARIO_MIFARE.md grew the store from 32 to
// 64 keys (the user's own dictionary) and bumped its layout version 1 -> 2.
// This check compiles the REAL MifareKeyStore.cpp (core/src) with no Arduino
// and no mbed and asserts the store's contract still holds:
//
//   * it fills to the new capacity and refuses the overflow,
//   * add() dedups,
//   * removeAt() keeps the remaining keys in order,
//   * a store round-trips through a (fake) ConfigStore unchanged,
//   * a record from an OLDER layout is rejected — by its stale version byte
//     AND by its wrong size — so the store falls back to empty instead of
//     being misread.
//
// Exit 0 = every assertion held. Driven by test_mifare_keystore.py, which also
// drops the throwaway <Arduino.h> the firmware headers include.

#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <map>
#include <string>
#include <vector>

#include <ConfigStore.h>

#include "MifareKeyStore.h"

// ── Fake ConfigStore ────────────────────────────────────────────────────────
//
// A map of fixed-size blobs with the SAME reject-on-size-mismatch rule as the
// real TDBStore-backed store (core/src/ConfigStore.cpp): loadBlob returns false
// when the stored record was written at a different size. That rule is half of
// what makes an old-layout record safe, so the fake has to honour it.
//
// Only the three members MifareKeyStore.cpp actually calls are defined here;
// the rest of ConfigStore stays declared-but-unreferenced.
namespace {
std::map<std::string, std::vector<uint8_t>> g_blobs;
const char kKey[] = "mifarekeys"; // must match MifareKeyStore.cpp's TDBStore key
} // namespace

ConfigStore::~ConfigStore() {}

bool ConfigStore::loadBlob(const char *key, void *buf, size_t size) {
  auto it = g_blobs.find(key);
  if (it == g_blobs.end() || it->second.size() != size) {
    return false; // no record, or one written at another size
  }
  memcpy(buf, it->second.data(), size);
  return true;
}

bool ConfigStore::saveBlob(const char *key, const void *buf, size_t size) {
  const uint8_t *b = static_cast<const uint8_t *>(buf);
  g_blobs[key] = std::vector<uint8_t>(b, b + size);
  return true;
}

// ── helpers ─────────────────────────────────────────────────────────────────
static void keyN(uint8_t out[6], int n) {
  for (int i = 0; i < 6; i++) {
    out[i] = (uint8_t)(n + i);
  }
}

int main() {
  // The Fase 1 constants themselves — the change this check guards.
  assert(MIFARE_KEYSTORE_MAX == 64 && "Fase 1: user-dictionary capacity");
  assert(MIFARE_KEYSTORE_VERSION == 2 && "Fase 1: layout version bump");

  MifareKeyStore s;
  mifareKeyStoreInit(s);
  assert(s.count == 0 && s.flags == 0 && s.version == MIFARE_KEYSTORE_VERSION);

  // add + dedup (while there is still room, so dedup is tested on its own and
  // not masked by the full-store refusal).
  uint8_t k0[6], k1[6], k2[6];
  keyN(k0, 0);
  keyN(k1, 10);
  keyN(k2, 20);
  assert(mifareKeyStoreAdd(s, k0));
  assert(mifareKeyStoreAdd(s, k1));
  assert(mifareKeyStoreAdd(s, k2));
  assert(s.count == 3);
  assert(!mifareKeyStoreAdd(s, k0) && "dedup refuses a stored key");
  assert(s.count == 3);
  assert(mifareKeyStoreIndexOf(s, k1) == 1);

  // removeAt keeps order: drop slot 1 (k1), k2 shifts down into it.
  assert(mifareKeyStoreRemoveAt(s, 1));
  assert(s.count == 2);
  assert(memcmp(s.keys[1], k2, 6) == 0 && "remove keeps the tail's order");
  assert(mifareKeyStoreIndexOf(s, k1) < 0 && "removed key is gone");

  // fill to the cap and refuse the overflow.
  for (int n = 100; s.count < MIFARE_KEYSTORE_MAX; n++) {
    uint8_t k[6];
    keyN(k, n);
    assert(mifareKeyStoreAdd(s, k));
  }
  assert(s.count == MIFARE_KEYSTORE_MAX);
  uint8_t over[6];
  keyN(over, 250);
  assert(!mifareKeyStoreAdd(s, over) && "add past the cap fails");
  assert(s.count == MIFARE_KEYSTORE_MAX);

  // round-trip through the fake flash, flags and all.
  ConfigStore config;
  s.flags = MIFARE_KEYSTORE_FLAG_AUTOSTORE | MIFARE_KEYSTORE_FLAG_STANDALONE;
  assert(mifareKeyStoreSave(config, s));
  MifareKeyStore loaded;
  assert(mifareKeyStoreLoad(config, loaded) && "a v2 record loads back");
  assert(loaded.count == s.count);
  assert(loaded.flags == s.flags);
  assert(memcmp(loaded.keys, s.keys, sizeof(s.keys)) == 0 &&
         "keys survive the round-trip");

  // reject an old layout, case (a): current size, stale version byte -> the
  // version check in mifareKeyStoreLoad() rejects it and resets to empty.
  {
    MifareKeyStore stale = s;
    stale.version = 1; // the Fase 0 layout
    const uint8_t *raw = reinterpret_cast<const uint8_t *>(&stale);
    g_blobs[kKey] = std::vector<uint8_t>(raw, raw + sizeof(stale));
    MifareKeyStore out;
    assert(!mifareKeyStoreLoad(config, out) && "stale version rejected");
    assert(out.count == 0 && out.version == MIFARE_KEYSTORE_VERSION &&
           "falls back to a clean empty store");
  }

  // reject an old layout, case (b): an old 32-key v1 record is 3 + 32*6 = 195
  // bytes, a different size -> loadBlob rejects it before the version is even
  // read.
  {
    std::vector<uint8_t> oldV1(3 + 32 * 6, 0);
    oldV1[0] = 1; // version 1
    g_blobs[kKey] = oldV1;
    MifareKeyStore out;
    assert(!mifareKeyStoreLoad(config, out) && "old-size record rejected");
    assert(out.count == 0);
  }

  printf("mifare_keystore self-check OK (MAX=%u, VERSION=%u, sizeof=%zu)\n",
         (unsigned)MIFARE_KEYSTORE_MAX, (unsigned)MIFARE_KEYSTORE_VERSION,
         sizeof(MifareKeyStore));
  return 0;
}
