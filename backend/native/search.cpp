// Bounded UTF-8 fuzzy retrieval kernel. C ABI: no Python runtime dependency.
#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <map>
#include <string>
#include <utility>
#include <vector>

namespace {
using Text = std::u32string;
constexpr std::size_t kMaxBytes = 8192;
constexpr std::size_t kMaxQueryPoints = 512;
constexpr std::size_t kMaxTextPoints = 2048;
constexpr std::size_t kMaxTokens = 256;

bool decode(const char* data, std::size_t size, Text& out) {
    for (std::size_t i = 0; i < size;) {
        const auto lead = static_cast<unsigned char>(data[i++]);
        char32_t cp = 0;
        std::size_t extra = 0;
        char32_t minimum = 0;
        if (lead < 0x80) { cp = lead; }
        else if (lead >= 0xC2 && lead <= 0xDF) { cp = lead & 0x1F; extra = 1; minimum = 0x80; }
        else if (lead >= 0xE0 && lead <= 0xEF) { cp = lead & 0x0F; extra = 2; minimum = 0x800; }
        else if (lead >= 0xF0 && lead <= 0xF4) { cp = lead & 0x07; extra = 3; minimum = 0x10000; }
        else { return false; }
        if (i + extra > size) { return false; }
        for (std::size_t j = 0; j < extra; ++j) {
            const auto next = static_cast<unsigned char>(data[i++]);
            if ((next & 0xC0) != 0x80) { return false; }
            cp = (cp << 6) | (next & 0x3F);
        }
        if (cp < minimum || cp > 0x10FFFF || (cp >= 0xD800 && cp <= 0xDFFF)) { return false; }
        out.push_back(cp);
    }
    return true;
}

std::vector<Text> tokens(const Text& value) {
    std::vector<Text> out;
    Text current;
    for (char32_t cp : value) {
        if (cp == U' ' || cp == U'\t' || cp == U'\n' || cp == U'\r') {
            if (!current.empty()) { out.push_back(std::move(current)); current.clear(); }
        } else { current.push_back(cp); }
    }
    if (!current.empty()) { out.push_back(std::move(current)); }
    return out;
}

bool numeric(const Text& word) {
    return std::any_of(word.begin(), word.end(), [](char32_t cp) { return cp >= U'0' && cp <= U'9'; });
}

// Optimal string alignment distance includes one adjacent transposition.
double edit_similarity(const Text& a, const Text& b) {
    if (a == b) { return 1.0; }
    if (a.empty() || b.empty()) { return 0.0; }
    std::vector<std::size_t> previous(b.size() + 1), previous2(b.size() + 1), current(b.size() + 1);
    for (std::size_t j = 0; j <= b.size(); ++j) { previous[j] = j; }
    for (std::size_t i = 1; i <= a.size(); ++i) {
        current[0] = i;
        for (std::size_t j = 1; j <= b.size(); ++j) {
            current[j] = std::min({previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (a[i - 1] == b[j - 1] ? 0 : 1)});
            if (i > 1 && j > 1 && a[i - 1] == b[j - 2] && a[i - 2] == b[j - 1]) {
                current[j] = std::min(current[j], previous2[j - 2] + 1);
            }
        }
        previous2.swap(previous);
        previous.swap(current);
    }
    return 1.0 - static_cast<double>(previous[b.size()]) / static_cast<double>(std::max(a.size(), b.size()));
}

double trigram_similarity(const Text& a, const Text& b) {
    if (a == b) { return 1.0; }
    if (a.empty() || b.empty()) { return 0.0; }
    const std::size_t width = std::min<std::size_t>(3, std::min(a.size(), b.size()));
    std::map<Text, std::size_t> counts;
    for (std::size_t i = 0; i + width <= a.size(); ++i) { ++counts[a.substr(i, width)]; }
    std::size_t intersection = 0;
    for (std::size_t i = 0; i + width <= b.size(); ++i) {
        auto found = counts.find(b.substr(i, width));
        if (found != counts.end() && found->second > 0) { ++intersection; --found->second; }
    }
    return 2.0 * static_cast<double>(intersection) / static_cast<double>(a.size() + b.size() - 2 * width + 2);
}

double token_similarity(const Text& a, const Text& b) {
    if (a == b) { return 1.0; }
    // Numeric product specifications and identifiers are never typo-expanded.
    if (numeric(a) || numeric(b)) { return 0.0; }
    return 0.65 * edit_similarity(a, b) + 0.35 * trigram_similarity(a, b);
}

double score(const Text& query, const Text& text, const std::vector<Text>& qtokens, const std::vector<Text>& ttokens) {
    if (query.empty() || text.empty()) { return 0.0; }
    if (query == text) { return 1.0; }
    std::vector<bool> used(ttokens.size(), false);
    double coverage = 0.0;
    bool missing_numeric = false;
    for (const auto& q : qtokens) {
        double best = 0.0;
        std::size_t best_index = ttokens.size();
        for (std::size_t j = 0; j < ttokens.size(); ++j) {
            if (used[j]) { continue; }
            const double candidate = token_similarity(q, ttokens[j]);
            if (candidate > best) { best = candidate; best_index = j; }
        }
        if (best >= 0.45 && best_index < ttokens.size()) { used[best_index] = true; coverage += best; }
        if (numeric(q) && best < 1.0) { missing_numeric = true; }
    }
    coverage /= static_cast<double>(qtokens.size());
    double result = 0.70 * coverage + 0.20 * trigram_similarity(query, text) + 0.10 * edit_similarity(query, text);
    // An exact token subset is excellent retrieval evidence, but not availability.
    if (coverage == 1.0) { result = std::max(result, 0.94); }
    if (missing_numeric) { result = std::min(result, 0.55); }
    return std::max(0.0, std::min(1.0, result));
}
}  // namespace

extern "C" {
int procure_search_abi_version() noexcept { return 1; }

// 0=success; 1=invalid argument; 2=invalid UTF-8; 3=limit; 4=internal error.
int procure_fuzzy_similarity(const char* query, std::size_t query_size,
                             const char* text, std::size_t text_size,
                             double* result) noexcept {
    if (!result || (!query && query_size) || (!text && text_size)) { return 1; }
    *result = 0.0;
    if (query_size > kMaxBytes || text_size > kMaxBytes) { return 3; }
    try {
        Text q, t;
        if (!decode(query, query_size, q) || !decode(text, text_size, t)) { return 2; }
        if (q.size() > kMaxQueryPoints || t.size() > kMaxTextPoints) { return 3; }
        auto qt = tokens(q);
        auto tt = tokens(t);
        if (qt.size() > kMaxTokens || tt.size() > kMaxTokens) { return 3; }
        if (qt.empty() || tt.empty()) { return 0; }
        *result = score(q, t, qt, tt);
        return 0;
    } catch (...) { return 4; }
}
}
