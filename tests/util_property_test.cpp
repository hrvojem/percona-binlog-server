// Copyright (c) 2026 Percona and/or its affiliates.
//
// This program is free software; you can redistribute it and/or modify
// it under the terms of the GNU General Public License, version 2.0,
// as published by the Free Software Foundation.
//
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
// GNU General Public License, version 2.0, for more details.
//
// You should have received a copy of the GNU General Public License
// along with this program; if not, write to the Free Software
// Foundation, Inc., 51 Franklin St, Fifth Floor, Boston, MA 02110-1301  USA

// Property-based tests for the util helpers, built with Hegel
// (https://hegel.dev): the byte span codecs at their contract edges (invalid
// widths, empty spans), semantic_version, hex_value and flag_set.
//
// These are the cases that fail because of known bugs, and that the
// example-based util / byte_span_encoding unit tests cannot hold: a failing
// unit test makes the whole ctest run fail, while a property test case can be
// listed in extra/qa/nightly/known_failures.txt on its own.

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <exception>
#include <new>
#include <optional>
#include <span>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

#include <boost/lexical_cast.hpp>

#include <boost/container/small_vector.hpp> // IWYU pragma: keep

#define BOOST_TEST_MODULE UtilPropertyTests
// this include is needed as it provides the 'main()' function
// NOLINTNEXTLINE(misc-include-cleaner)
#include <boost/test/unit_test.hpp>

#include <boost/test/unit_test_suite.hpp>

#include <hegel/hegel.h>

#include "property_test_helpers.hpp"

#include "util/byte_span_extractors.hpp"
#include "util/byte_span_fwd.hpp"
#include "util/byte_span_inserters.hpp"
#include "util/flag_set.hpp"
#include "util/hex_value.hpp"
#include "util/semantic_version.hpp"

namespace {

namespace gs = hegel::generators;

using property_testing::require;
using property_testing::run_property;

[[nodiscard]] std::vector<std::byte>
to_bytes(const std::vector<std::uint8_t> &values) {
  std::vector<std::byte> result(std::size(values));
  std::ranges::transform(values, std::begin(result),
                         [](std::uint8_t value) { return std::byte{value}; });
  return result;
}

// ---------------------------------------------------------------------------
// checked fixed-int codecs: the width must be in [1, sizeof(T)]
// ---------------------------------------------------------------------------

// widths up to sizeof(T) + max_extra_width are drawn; the span is long
// enough for any of them, so that only the width can make a call fail
constexpr std::size_t max_extra_width{8U};
constexpr std::size_t codec_buffer_size{sizeof(std::uint64_t) +
                                        max_extra_width};

template <typename T>
void require_insertion_rejects_width(std::size_t width,
                                     std::uint64_t raw_value) {
  std::array<std::byte, codec_buffer_size> buffer{};
  util::byte_span remainder{buffer};
  const bool accepted{util::insert_fixed_int_to_byte_span_checked(
      remainder, static_cast<T>(raw_value), width)};
  require(!accepted, "insert_fixed_int_to_byte_span_checked() of a " +
                         std::to_string(sizeof(T)) +
                         "-byte integer with width " + std::to_string(width) +
                         " returned true");
  require(std::size(remainder) == std::size(buffer),
          "a refused insertion consumed " +
              std::to_string(std::size(buffer) - std::size(remainder)) +
              " byte(s)");
}

template <typename T> void require_extraction_rejects_width(std::size_t width) {
  const std::array<std::byte, codec_buffer_size> buffer{};
  util::const_byte_span remainder{buffer};
  T value{};
  const bool accepted{
      util::extract_fixed_int_from_byte_span_checked(remainder, value, width)};
  require(!accepted, "extract_fixed_int_from_byte_span_checked() of a " +
                         std::to_string(sizeof(T)) +
                         "-byte integer with width " + std::to_string(width) +
                         " returned true");
  require(std::size(remainder) == std::size(buffer),
          "a refused extraction consumed " +
              std::to_string(std::size(buffer) - std::size(remainder)) +
              " byte(s)");
}

// 0 or a width wider than the integer
[[nodiscard]] gs::Generator<std::size_t> invalid_widths(std::size_t size) {
  return gs::one_of<std::size_t>(
      {gs::just(std::size_t{0U}),
       gs::integers<std::size_t>(
           {.min_value = size + 1U, .max_value = size + max_extra_width})});
}

// ---------------------------------------------------------------------------
// flag_set
// ---------------------------------------------------------------------------

enum class test_flag : std::uint8_t { first = 1U, second = 2U, third = 4U };

} // anonymous namespace

// the unsigned '_checked' fixed-int inserter only checks that the span is
// long enough: width 0 or a width wider than the integer returns true (and
// trips an assert in the unchecked inserter in Debug builds); the signed
// overload already refuses both
BOOST_AUTO_TEST_CASE(ByteSpanCheckedFixedIntInsertionRejectsInvalidWidth) {
  run_property([](hegel::TestCase &tc) {
    const auto raw_value{tc.draw("value", gs::integers<std::uint64_t>())};
    switch (tc.draw("type_size", gs::sampled_from<std::size_t>({1U, 2U, 4U,
                                                                 8U}))) {
    case sizeof(std::uint8_t):
      require_insertion_rejects_width<std::uint8_t>(
          tc.draw("width", invalid_widths(sizeof(std::uint8_t))), raw_value);
      break;
    case sizeof(std::uint16_t):
      require_insertion_rejects_width<std::uint16_t>(
          tc.draw("width", invalid_widths(sizeof(std::uint16_t))), raw_value);
      break;
    case sizeof(std::uint32_t):
      require_insertion_rejects_width<std::uint32_t>(
          tc.draw("width", invalid_widths(sizeof(std::uint32_t))), raw_value);
      break;
    default:
      require_insertion_rejects_width<std::uint64_t>(
          tc.draw("width", invalid_widths(sizeof(std::uint64_t))), raw_value);
      break;
    }
  });
}

// the extractor counterpart. A width wider than the integer is drawn for
// std::uint8_t only: for the wider types the unchecked extractor would
// memcpy() past the local integer in Release builds (a stack overwrite
// rather than a clean test failure)
BOOST_AUTO_TEST_CASE(ByteSpanCheckedFixedIntExtractionRejectsInvalidWidth) {
  run_property([](hegel::TestCase &tc) {
    switch (tc.draw("type_size", gs::sampled_from<std::size_t>({1U, 2U, 4U,
                                                                 8U}))) {
    case sizeof(std::uint8_t):
      require_extraction_rejects_width<std::uint8_t>(
          tc.draw("width", invalid_widths(sizeof(std::uint8_t))));
      break;
    case sizeof(std::uint16_t):
      require_extraction_rejects_width<std::uint16_t>(0U);
      break;
    case sizeof(std::uint32_t):
      require_extraction_rejects_width<std::uint32_t>(0U);
      break;
    default:
      require_extraction_rejects_width<std::uint64_t>(0U);
      break;
    }
  });
}

// copying a byte span in and out round trips, the empty span included: a
// std::span over an empty std::vector has a null data(), and memcpy() with a
// null pointer is undefined even for 0 bytes (only UndefinedBehaviorSanitizer
// builds report it)
BOOST_AUTO_TEST_CASE(ByteSpanCopyRoundTrip) {
  run_property([](hegel::TestCase &tc) {
    static constexpr std::size_t max_payload_size{32U};
    static constexpr std::size_t max_slack{4U};
    const auto payload{to_bytes(tc.draw(
        "payload",
        gs::one_of<std::vector<std::uint8_t>>(
            {gs::just(std::vector<std::uint8_t>{}),
             gs::vectors(gs::integers<std::uint8_t>(),
                         {.max_size = max_payload_size})})))};
    const auto slack{tc.draw(
        "slack", gs::integers<std::size_t>({.min_value = 0U,
                                            .max_value = max_slack}))};

    std::vector<std::byte> buffer(std::size(payload) + slack);
    util::byte_span insertion_remainder{buffer};
    require(util::insert_byte_span_to_byte_span_checked(
                insertion_remainder, util::const_byte_span{payload}),
            "a payload of " + std::to_string(std::size(payload)) +
                " byte(s) did not fit into " +
                std::to_string(std::size(buffer)));
    require(std::size(insertion_remainder) == slack,
            "the insertion did not consume exactly the payload");

    std::vector<std::byte> restored(std::size(payload));
    util::const_byte_span extraction_remainder{buffer};
    require(util::extract_byte_span_from_byte_span_checked(
                extraction_remainder, std::span<std::byte>{restored}),
            "a payload of " + std::to_string(std::size(payload)) +
                " byte(s) could not be extracted again");
    require(std::size(extraction_remainder) == slack,
            "the extraction did not consume exactly the payload");
    require(restored == payload, "the payload of " +
                                     std::to_string(std::size(payload)) +
                                     " byte(s) did not round trip");
  });
}

// the numeric encoding of a server version (major * 10000 + minor * 100 +
// patch) holds components up to 99, the parser accepts up to 255: "8.2.100"
// would be encoded as 80300, which is 8.3.0. A version must survive its
// encoding, or be refused when it is parsed. (SemanticVersionEncodingRoundTrip
// in config_value_property_test only draws components up to 99.)
BOOST_AUTO_TEST_CASE(SemanticVersionSurvivesEncoding) {
  run_property([](hegel::TestCase &tc) {
    static constexpr unsigned encodable_max{99U};
    static constexpr unsigned parsable_max{255U};
    const auto component{[&tc](const char *name) {
      return tc.draw(
          name, gs::one_of<unsigned>({gs::integers<unsigned>(
                                {.min_value = 0U, .max_value = encodable_max}),
                            gs::integers<unsigned>(
                                {.min_value = 0U, .max_value = parsable_max})}));
    }};
    const auto major{component("major")};
    const auto minor{component("minor")};
    const auto patch{component("patch")};
    const std::string text{std::to_string(major) + '.' +
                           std::to_string(minor) + '.' +
                           std::to_string(patch)};
    std::optional<util::semantic_version> parsed;
    try {
      parsed.emplace(std::string_view{text});
    } catch (const std::exception &) {
      return; // refusing it is fine
    }
    const util::semantic_version decoded{parsed->get_encoded()};
    require(decoded.get_major() == parsed->get_major() &&
                decoded.get_minor() == parsed->get_minor() &&
                decoded.get_patch() == parsed->get_patch(),
            "server version '" + text + "' was accepted, but encodes as " +
                std::to_string(parsed->get_encoded()) +
                ", which decodes as " + decoded.get_string());
  });
}

// binlog metadata stores hex values as JSON strings through
// boost::lexical_cast (operator<< / operator>>): every value, the empty one
// included, must read back as itself. An empty value is written as "", and
// operator>> cannot extract a word from it
BOOST_AUTO_TEST_CASE(HexValueLexicalCastRoundTrip) {
  run_property([](hegel::TestCase &tc) {
    static constexpr std::size_t max_value_size{40U};
    const auto data{to_bytes(tc.draw(
        "data", gs::vectors(gs::integers<std::uint8_t>(),
                            {.max_size = max_value_size})))};
    const util::hex_value value{util::const_byte_span{data}};
    const auto text{boost::lexical_cast<std::string>(value)};
    util::hex_value restored{};
    try {
      restored = boost::lexical_cast<util::hex_value>(text);
    } catch (const std::exception &e) {
      throw std::runtime_error{"hex value '" + text + "' (" +
                               std::to_string(std::size(data)) +
                               " byte(s)) cannot be read back: " + e.what()};
    }
    require(restored == value, "hex value '" + text + "' was read back as '" +
                                   restored.to_hex_string() + "'");
  });
}

// assigning a malformed hex string throws, but must leave the value as it
// was (the buffer is resized before boost::algorithm::unhex() throws, so an
// empty value is "00" after assign("zz"))
BOOST_AUTO_TEST_CASE(HexValueFailedAssignmentKeepsValue) {
  run_property([](hegel::TestCase &tc) {
    static constexpr std::size_t max_value_size{20U};
    const auto data{to_bytes(tc.draw(
        "data", gs::vectors(gs::integers<std::uint8_t>(),
                            {.max_size = max_value_size})))};
    util::hex_value value{util::const_byte_span{data}};
    const auto before{value.to_hex_string()};
    // an even-length string with a non-hex character in it
    std::string text{
        tc.draw("valid_prefix", gs::from_regex("([0-9a-fA-F]{2}){0,12}", true))};
    text += tc.draw("invalid", gs::sampled_from<std::string>(
                                   {"zz", "g0", "0x", " 1", "-1", "0G"}));
    text += tc.draw("valid_suffix",
                    gs::from_regex("([0-9a-fA-F]{2}){0,4}", true));
    bool threw{false};
    try {
      value.assign(std::string_view{text});
    } catch (const std::exception &) {
      threw = true;
    }
    require(threw, "malformed hex string '" + text + "' was accepted");
    require(value.to_hex_string() == before,
            "after the failed assignment of '" + text + "' the value '" +
                before + "' became '" + value.to_hex_string() + "'");
  });
}

// a default-initialized flag_set must be empty: its bits have no default
// member initializer, so 'util::flag_set<E> flags;' holds whatever the memory
// held (every current use is value-initialized, so the defect is latent).
// The storage is filled with a drawn byte and a flag_set is default-
// initialized in it; the storage's bytes are then inspected (reading the
// indeterminate bits through the object would itself be undefined)
BOOST_AUTO_TEST_CASE(FlagSetDefaultInitializedIsEmpty) {
  run_property([](hegel::TestCase &tc) {
    using set_type = util::flag_set<test_flag>;
    const auto filler{tc.draw(
        "memory_byte", gs::integers<std::uint8_t>(
                           {.min_value = 1U, .max_value = 0xFFU}))};
    alignas(set_type) std::array<unsigned char, sizeof(set_type)> memory{};
    std::ranges::fill(memory, filler);
    // NOLINTNEXTLINE(cppcoreguidelines-owning-memory)
    [[maybe_unused]] const auto *const flags{new (std::data(memory)) set_type};
    // keeps the optimizer from treating the storage as indeterminate: the
    // bytes are read as they are
    __asm__ __volatile__("" : : "r"(std::data(memory)) : "memory");
    const bool zeroed{std::ranges::all_of(
        memory, [](unsigned char value) { return value == 0U; })};
    require(zeroed, "default-initializing a flag_set leaves its bits as the "
                    "memory held them (the byte " +
                        std::to_string(filler) + ")");
  });
}
