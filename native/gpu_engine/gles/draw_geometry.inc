// Included in the layer's anonymous namespace to use the next-driver dispatch.
constexpr GLenum kArray = 0x8892, kElement = 0x8893;
constexpr size_t kMaxWindow = 128 * 1024;
constexpr size_t kMaxPreviewBytes = 16 * 1024 * 1024;

// Never map an application mapping, consume its GL errors, or read client pointers.
struct DrawReader {
  PFN_glGetIntegerv get = load_or_resolve_proc(g_next_glGetIntegerv, "glGetIntegerv");
  PFN_glGetBufferParameteriv param = load_or_resolve_proc(g_next_glGetBufferParameteriv, "glGetBufferParameteriv");
  PFN_glBindBuffer bind = load_or_resolve_proc(g_next_glBindBuffer, "glBindBuffer");
  std::string version = gl_string(load_or_resolve_proc(g_next_glGetString, "glGetString"), GL_VERSION);
  bool es3 = version.find("OpenGL ES 3.") != std::string::npos;
  GLint original = -1;
  bool changed = false;
  const char* reason = "buffer data not observed";

  ~DrawReader() { if (changed) bind(kArray, original); }
  GLint integer(GLenum key) const {
    GLint value = -1;
    if (get) get(key, &value);
    return value;
  }
  // Prefer shader position semantics. Location zero is only a convention when
  // reflection is unavailable, never a reason to synthesize vertex bytes.
  GLint position_slot() const {
    GLint program = integer(0x8B8D);
    if (program <= 0) return 0;
    state().bind_program(register_program(program));
    auto info = load_or_resolve_proc(g_next_glGetProgramiv, "glGetProgramiv");
    auto active = load_or_resolve_proc(g_next_glGetActiveAttrib, "glGetActiveAttrib");
    auto location = load_or_resolve_proc(g_next_glGetAttribLocation, "glGetAttribLocation");
    if (!info || !active || !location) return 0;
    GLint count = 0;
    info(program, 0x8B89, &count);
    for (GLint i = 0; i < std::min(count, 32); ++i) {
      GLchar name[256] = {};
      GLsizei length = 0;
      GLint size = 0;
      GLenum type = 0;
      active(program, i, sizeof(name), &length, &size, &type, name);
      if (length <= 0 || size_t(length) >= sizeof(name)) continue;
      std::string label(name, length);
      for (char& c : label) c = char(std::tolower(static_cast<unsigned char>(c)));
      if (label.find("position") != std::string::npos || label == "pos" ||
          label == "apos" || label == "a_pos" || label == "vertex")
        return location(program, name);
    }
    return 0;
  }
  bool select(GLuint name) {
    if (!name || original < 0 || !bind) return false;
    if (integer(0x8894) != GLint(name)) {
      changed = true;
      bind(kArray, name);
    }
    return integer(0x8894) == GLint(name);
  }
  GLint length(GLenum target, uint32_t id) const {
    GLint size = -1;
    if (id && param) param(target, 0x8764, &size);
    if (size >= 0) state().set_buffer_length(id, size);
    return size;
  }
  bool read(GLenum target, uint32_t id, uint64_t offset, size_t bytes,
            void* out, bool live) {
    if (!id || !bytes || bytes > kMaxWindow || offset > UINT64_MAX - bytes) {
      reason = "invalid or oversized buffer range";
      return false;
    }
    if (g_preview_bytes.load() >= kMaxPreviewBytes ||
        g_preview_bytes.fetch_add(bytes) + bytes > kMaxPreviewBytes) {
      reason = "capture readback budget exhausted";
      return false;
    }
    GLint size = live ? length(target, id) : -1;
    if (size >= 0 && offset + bytes > uint64_t(size)) {
      reason = "draw exceeds buffer size";
      return false;
    }
    if (!live || !es3 || !param) return state().read_snapshot(id, offset, bytes, out);
    GLint mapped = -1;
    param(target, 0x88BC, &mapped);
    if (mapped != 0 || size < 0) {
      reason = "buffer already mapped or size unknown";
      return false;
    }
    auto map = load_or_resolve_proc(g_next_glMapBufferRange, "glMapBufferRange");
    auto unmap = load_or_resolve_proc(g_next_glUnmapBuffer, "glUnmapBuffer");
    if (!map || !unmap) return state().read_snapshot(id, offset, bytes, out);
    void* pointer = map(target, GLintptr(offset), GLsizeiptr(bytes), 1u);
    if (!pointer) {
      reason = "read-only mapping failed";
      return false;
    }
    std::memcpy(out, pointer, bytes);
    if (unmap(target)) return true;
    reason = "driver rejected mapped data";
    return false;
  }
};

void capture_geometry(int32_t count, int32_t first, GLenum type, uint64_t offset,
                      int32_t base, bool indirect = false) noexcept {
  try {
    if (!state().capture_active()) return;
    using Json = nlohmann::json;
    Json result = {{"status", "unavailable"}, {"reason", ""}, {"attributes", Json::array()},
                   {"positions", Json::array()}, {"indices", Json::array()}};
    uint32_t position = 0;
    auto finish = [&](const char* why) {
      result["reason"] = why;
      state().set_draw_geometry(std::move(result), position);
    };
    DrawReader reader;
    auto attr = load_or_resolve_proc(g_next_glGetVertexAttribiv, "glGetVertexAttribiv");
    auto pointer = load_or_resolve_proc(g_next_glGetVertexAttribPointerv, "glGetVertexAttribPointerv");
    if (reader.es3) {
      GLint vao = reader.integer(0x85B5);
      if (vao >= 0) state().bind_vertex_array(vao);
    }
    GLint element = reader.integer(0x8895);
    if (element >= 0) {
      auto id = register_buffer(element, kElement);
      state().bind_buffer(kElement, id);
      reader.length(kElement, id);
    }
    const size_t width = type == 0x1401 ? 1 : type == 0x1403 ? 2 : type == 0x1405 ? 4 : 0;
    if (indirect) {
      GLint name = reader.integer(0x8F43);
      if (name >= 0) state().bind_buffer(kGlDrawIndirectBuffer, register_buffer(name, kGlDrawIndirectBuffer));
      auto id = state().bound_buffer(kGlDrawIndirectBuffer);
      uint32_t args[5] = {};
      size_t bytes = type ? 20 : 16;
      if (!reader.read(kGlDrawIndirectBuffer, id, offset, bytes, args, name > 0)) {
        state().record_buffer_data(kGlDrawIndirectBuffer, nullptr, 0, 0, false);
        return finish(reader.reason);
      }
      state().record_buffer_data(kGlDrawIndirectBuffer, args, bytes, offset, false);
      count = int32_t(args[0]);
      first = type ? 0 : int32_t(args[2]);
      base = type ? int32_t(args[3]) : 0;
      offset = uint64_t(args[2]) * width;
    }
    auto vao = state().vertex_array();
    std::map<GLuint, GLuint> names;
    GLint slots = attr && pointer ? reader.integer(0x8869) : -1;
    if (slots > 0) {
      reader.original = reader.integer(0x8894);
      vao.attributes.clear();
      bool separate = reader.es3 && reader.version.find("OpenGL ES 3.0") == std::string::npos;
      auto stride = separate ? load_or_resolve_proc(g_next_glGetIntegeri_v, "glGetIntegeri_v") : nullptr;
      auto offset64 = separate ? load_or_resolve_proc(g_next_glGetInteger64i_v, "glGetInteger64i_v") : nullptr;
      for (GLuint i = 0; i < GLuint(std::min(slots, 32)); ++i) {
        auto query = [&](GLenum key) { GLint value = 0; attr(i, key, &value); return GLuint(value); };
        if (!query(0x8622)) continue;
        auto& a = vao.attributes[i];
        a.enabled = true;
        a.type = query(0x8625);
        a.components = query(0x8623);
        a.stride = query(0x8624);
        a.normalized = query(0x886A);
        a.divisor = reader.es3 ? query(0x88FE) : 0;
        a.integer = reader.es3 && query(0x88FD);
        void* ptr = nullptr;
        pointer(i, 0x8645, &ptr);
        a.offset = reinterpret_cast<uintptr_t>(ptr);
        if (stride && offset64) {
          GLuint binding = query(0x82D4);
          GLint step = -1;
          int64_t start = -1;
          stride(0x82D8, binding, &step);
          offset64(0x82D7, binding, &start);
          if (step >= 0 && start >= 0) {
            a.stride = step;
            a.offset = uint64_t(start) + query(0x82D5);
            a.constant = step == 0;
          }
        }
        GLuint name = query(0x889F);
        a.buffer = register_buffer(name, kArray);
        if (name && names.emplace(a.buffer, name).second && reader.select(name))
          reader.length(kArray, a.buffer);
      }
    }
    const auto location = reader.position_slot();
    const Recorder::Attribute* pos = nullptr;
    for (const auto& item : vao.attributes) {
      const auto& a = item.second;
      if (!a.enabled) continue;
      result["attributes"].push_back({{"index", item.first}, {"buffer", a.buffer},
          {"size", a.components}, {"type", a.type}, {"normalized", a.normalized},
          {"stride", a.stride}, {"offset", a.buffer ? a.offset : 0}, {"divisor", a.divisor},
          {"integer", a.integer}});
      if (item.first == GLuint(location) && !a.divisor) pos = &a;
    }
    if (!pos || !pos->buffer) return finish("no enabled buffer-backed position attribute");
    position = pos->buffer;
    if (pos->type != 0x1406 || pos->components < 2 || pos->components > 4 || pos->integer)
      return finish("unsupported position format");
    if (count <= 0 || first < 0) return finish("empty or invalid draw range");
    if (g_preview_count.fetch_add(1) >= 512) return finish("capture preview budget exhausted");
    const size_t n = std::min(count, 768);
    std::vector<uint8_t> raw(n * width);
    if (type) {
      if (!width || !vao.element) return finish("unsupported or client-memory indices");
      if (!reader.read(kElement, vao.element, offset, raw.size(), raw.data(), element > 0))
        return finish(reader.reason);
    }
    const size_t components = std::min(3u, pos->components);
    const uint64_t stride = pos->constant ? 0 : pos->stride ? pos->stride : 4 * pos->components;
    std::map<uint32_t, size_t> remap;
    std::vector<uint32_t> unique;
    std::vector<size_t> indices;
    uint32_t lo = UINT32_MAX, hi = 0;
    for (size_t i = 0; i < n; ++i) {
      uint32_t index = 0;
      if (type) std::memcpy(&index, raw.data() + i * width, width);
      int64_t vertex = type ? int64_t(index) + base : int64_t(first) + int64_t(i);
      if (vertex < 0 || vertex > UINT32_MAX) return finish("invalid base vertex");
      auto low = std::min(lo, uint32_t(vertex)), high = std::max(hi, uint32_t(vertex));
      if ((high - low) * stride + 4 * components > kMaxWindow) break;
      lo = low;
      hi = high;
      auto inserted = remap.emplace(uint32_t(vertex), unique.size());
      if (inserted.second) unique.push_back(uint32_t(vertex));
      indices.push_back(inserted.first->second);
    }
    if (pos->offset > UINT64_MAX - lo * stride) return finish("position offset overflow");
    std::vector<uint8_t> data((hi - lo) * stride + 4 * components);
    if (!reader.read(kArray, position, pos->offset + lo * stride, data.size(), data.data(),
                     reader.select(names[position]))) return finish(reader.reason);
    Json vertices = Json::array();
    for (auto vertex : unique) {
      float xyz[3] = {};
      std::memcpy(xyz, data.data() + (vertex - lo) * stride, components * 4);
      for (float value : xyz) if (!std::isfinite(value)) return finish("non-finite position");
      vertices.push_back({xyz[0], xyz[1], xyz[2]});
    }
    bool partial = indices.size() < size_t(count);
    result["positions"] = std::move(vertices);
    result["indices"] = std::move(indices);
    result["status"] = partial ? "partial" : "complete";
    finish(partial ? "preview sample limit" : "");
  } catch (...) { log_error("geometry sampling failed"); }
}
