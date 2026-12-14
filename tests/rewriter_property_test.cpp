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

// Property-based tests for binsrv::events::rewriter, which renumbers and
// relocates events in the 'replication.rewrite' mode, built with Hegel
// (https://hegel.dev).
//
// - materialization: an event copied with any checksum mode parses back with
//   the right size, position and footer, and is otherwise unchanged;
// - rewriting a stream of transactions from one or more source binlogs (each
//   with its own logical clock: sequence_number restarting at 1) into local
//   binlog files (numbering restarting at 1 in each file, as the collector
//   does when it rotates at 'rewrite.file_size'):
//   * sequence numbers are 1, 2, 3, ... in every local file and
//     0 <= last_committed < sequence_number;
//   * dependencies are kept: every transaction that a transaction waited for
//     on the source (an earlier source binlog, or a transaction of its own
//     source binlog with sequence_number <= its last_committed) and that is
//     in the same local file must still be covered by the new
//     last_committed;
//   * next_event_position and transaction_length match where the events
//     land (also when a tagged GTID event shrinks because a large source
//     sequence_number is renumbered), and GTIDs and all other event
//     contents are unchanged.
//
// Source events always carry checksums, as the collector requires in the
// rewrite mode.
//
// Findings of Tomislav's suite:
// - a model of the collector's rewrite flow (one reader_context per
//   connection, created with 'replication.verify_checksum'; source preamble
//   events skipped, a local preamble generated, every other event rewritten
//   and processed) accepts a valid source stream with verify_checksum both
//   on and off (PBT-022, PBS-181);
// - materializing a FORMAT_DESCRIPTION event keeps its footer in every
//   checksum mode, since a FORMAT_DESCRIPTION event always has one (PBT-088).

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <exception>
#include <iterator>
#include <memory>
#include <optional>
#include <ostream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

// needed for binsrv::events::event_storage
#include <boost/container/small_vector.hpp> // IWYU pragma: keep

#define BOOST_TEST_MODULE RewriterPropertyTests
// this include is needed as it provides the 'main()' function
// NOLINTNEXTLINE(misc-include-cleaner)
#include <boost/test/unit_test.hpp>

#include <boost/test/unit_test_suite.hpp>

#include <hegel/hegel.h>

#include "property_test_helpers.hpp"

#include "binsrv/replication_mode_type.hpp"

#include "binsrv/gtids/common_types.hpp"
#include "binsrv/gtids/gtid.hpp"
#include "binsrv/gtids/gtid_set.hpp"
#include "binsrv/gtids/tag.hpp"
#include "binsrv/gtids/uuid.hpp"

#include "binsrv/events/checksum_algorithm_type.hpp"
#include "binsrv/events/code_type.hpp"
#include "binsrv/events/common_header_flag_type.hpp"
#include "binsrv/events/common_header_view.hpp"
#include "binsrv/events/common_types.hpp"
#include "binsrv/events/composite_binlog_name.hpp"
#include "binsrv/events/event.hpp"
#include "binsrv/events/event_view.hpp"
#include "binsrv/events/footer_view.hpp"
#include "binsrv/events/gtid_log_body.hpp"
#include "binsrv/events/gtid_log_flag_type.hpp"
#include "binsrv/events/gtid_log_post_header.hpp"
#include "binsrv/events/protocol_traits_fwd.hpp"
#include "binsrv/events/reader_context.hpp"
#include "binsrv/events/rewriter.hpp"
#include "binsrv/events/transaction_dependency_translator.hpp"

#include "util/byte_span_fwd.hpp"
#include "util/byte_span_inserters.hpp"
#include "util/crc_helpers.hpp"
#include "util/ctime_timestamp.hpp"
#include "util/semantic_version.hpp"
#include "util/timestamp_helpers.hpp"

namespace {

namespace gs = hegel::generators;
namespace events = binsrv::events;

using property_testing::require;
using property_testing::run_property;

using events::code_type;
using events::seq_no_t;

using header = events::common_header_view_base;

const util::semantic_version server_version{8U, 4U, 8U};
constexpr std::uint32_t server_id{42U};
constexpr std::size_t magic_size{events::magic_binlog_offset};
constexpr std::size_t footer_size{events::default_footer_length};

constexpr std::array<std::string_view, 2> uuid_pool{
    "11111111-aaaa-1111-aaaa-111111111111",
    "22222222-bbbb-2222-bbbb-222222222222"};
constexpr std::array<std::string_view, 2> tag_pool{"alpha", "beta"};

// a reader context positioned after the preamble of a binlog stream (an
// artificial ROTATE and a FORMAT_DESCRIPTION event), so that it knows the
// post header lengths of all event types of the server version (including
// QUERY), as when parsing events received from a server
[[nodiscard]] std::unique_ptr<events::reader_context>
make_context(bool with_checksum) {
  auto context{std::make_unique<events::reader_context>(
      server_version.get_encoded(), with_checksum,
      binsrv::replication_mode_type::gtid, "", 0U)};
  events::event_storage buffer;

  const events::common_header_flag_set artificial{
      events::common_header_flag_type::artificial};
  [[maybe_unused]] const auto rotate{
      events::event::create_event<code_type::rotate>(
          0U, util::ctime_timestamp{}, server_id, artificial,
          events::generic_post_header<code_type::rotate>{
              events::magic_binlog_offset},
          events::generic_body<code_type::rotate>{
              events::composite_binlog_name{"binlog", 1U}},
          with_checksum, buffer)};
  [[maybe_unused]] const auto rotate_info_only{context->process_event_view(
      events::event_view{*context, util::const_byte_span{buffer}})};

  [[maybe_unused]] const auto format_description{
      events::event::create_event<code_type::format_description>(
          static_cast<std::uint32_t>(events::magic_binlog_offset),
          util::ctime_timestamp{1700000000}, server_id, {},
          events::generic_post_header<code_type::format_description>{
              events::default_binlog_version, server_version,
              util::ctime_timestamp{1700000000},
              events::default_common_header_length,
              events::reader_context::get_hardcoded_post_header_lengths(
                  server_version.get_encoded())},
          events::generic_body<code_type::format_description>{
              with_checksum ? events::checksum_algorithm_type::crc32
                            : events::checksum_algorithm_type::off},
          true, buffer)};
  [[maybe_unused]] const auto format_description_info_only{
      context->process_event_view(
          events::event_view{*context, util::const_byte_span{buffer}})};
  return context;
}

[[nodiscard]] std::string describe_event(std::size_t index) {
  return "event " + std::to_string(index + 1U) + ": ";
}

// ---------------------------------------------------------------------------
// source transactions
// ---------------------------------------------------------------------------

struct source_transaction {
  bool tagged;
  std::size_t uuid_index;
  std::size_t tag_index;
  binsrv::gtids::gno_t gno;
  // the source binlog the transaction comes from, and its logical clock
  // there (sequence_number restarts at 1 in every source binlog, but a dump
  // that starts inside a binlog sees it begin anywhere)
  std::size_t source_binlog;
  seq_no_t sequence_number;
  seq_no_t last_committed;
  // sizes of the events following the GTID event
  std::vector<std::size_t> other_event_sizes;
};

std::ostream &operator<<(std::ostream &output,
                         const source_transaction &value) {
  output << (value.tagged ? "tagged " : "") << "u" << value.uuid_index;
  if (value.tagged) {
    output << ':' << tag_pool.at(value.tag_index);
  }
  output << ':' << value.gno << " (source binlog " << value.source_binlog
         << ", seq " << value.sequence_number << ", last_committed "
         << value.last_committed << ", " << std::size(value.other_event_sizes)
         << " more event(s))";
  return output;
}

// a QUERY event (post header of 13 bytes) is the smallest event after the
// GTID event: common header + post header + footer
constexpr std::size_t min_other_event_size{header::size_in_bytes + 13U +
                                           footer_size};
constexpr std::size_t max_other_event_size{300U};

[[nodiscard]] gs::Generator<std::vector<source_transaction>>
source_transactions() {
  return gs::compose([](const hegel::TestCase &tc) {
    static constexpr std::size_t max_source_binlogs{3U};
    static constexpr std::size_t max_transactions_per_binlog{8U};
    static constexpr std::size_t max_other_events{3U};
    std::vector<source_transaction> result;
    binsrv::gtids::gno_t next_gno{1U};
    const auto number_of_source_binlogs{tc.draw(gs::integers<std::size_t>(
        {.min_value = 1U, .max_value = max_source_binlogs}))};
    for (std::size_t binlog{0U}; binlog < number_of_source_binlogs; ++binlog) {
      const auto number_of_transactions{tc.draw(gs::integers<std::size_t>(
          {.min_value = 0U, .max_value = max_transactions_per_binlog}))};
      // the source numbers a binlog from 1, but a dump that starts inside a
      // busy binlog sees a large first sequence_number; renumbered from 1,
      // such a tagged GTID event shrinks, and so must its
      // transaction_length (Mull: rewriter.cpp's size loop)
      const auto first_sequence_number{tc.draw(gs::one_of(
          {gs::just(seq_no_t{1U}),
           gs::integers<seq_no_t>({.min_value = 2U,
                                   .max_value = seq_no_t{1U} << 40U})}))};
      for (std::size_t index{0U}; index < number_of_transactions; ++index) {
        const seq_no_t sequence_number{first_sequence_number + index};
        source_transaction transaction{
            .tagged = tc.draw(gs::booleans()),
            .uuid_index = tc.draw(gs::integers<std::size_t>(
                {.min_value = 0U, .max_value = std::size(uuid_pool) - 1U})),
            .tag_index = tc.draw(gs::integers<std::size_t>(
                {.min_value = 0U, .max_value = std::size(tag_pool) - 1U})),
            .gno = next_gno++,
            .source_binlog = binlog,
            .sequence_number = sequence_number,
            // a transaction depends on an earlier one of its binlog, or on
            // none of them (0)
            .last_committed = tc.draw(gs::integers<seq_no_t>(
                {.min_value = 0U, .max_value = sequence_number - 1U})),
            .other_event_sizes = tc.draw(gs::vectors(
                gs::integers<std::size_t>({.min_value = min_other_event_size,
                                           .max_value = max_other_event_size}),
                {.min_size = 1U, .max_size = max_other_events}))};
        result.push_back(std::move(transaction));
      }
    }
    return result;
  });
}

// ---------------------------------------------------------------------------
// encoding source events
// ---------------------------------------------------------------------------

void write_crc(events::event_storage &buffer) {
  const auto payload_size{std::size(buffer) - footer_size};
  const events::footer_updatable_view footer_uv{util::byte_span{
      std::next(std::data(buffer), static_cast<std::ptrdiff_t>(payload_size)),
      footer_size}};
  footer_uv.set_crc_raw(util::calculate_crc32(
      util::const_byte_span{std::data(buffer), payload_size}));
}

// a QUERY event with distinct content, a valid common header and a checksum
[[nodiscard]] events::event_storage make_other_event(std::size_t size,
                                                     std::uint64_t seed) {
  events::event_storage result(size);
  for (std::size_t index{0U}; index < size; ++index) {
    result[index] =
        static_cast<std::byte>((seed * 131U + index * 7U) & 0xFFU);
  }
  const auto write_field{[&result](std::size_t offset, auto value) {
    util::byte_span field{
        std::next(std::data(result), static_cast<std::ptrdiff_t>(offset)),
        sizeof value};
    util::insert_fixed_int_to_byte_span(field, value);
  }};
  write_field(header::timestamp_offset, std::uint32_t{1700000000U});
  write_field(header::type_code_offset,
              static_cast<std::uint8_t>(code_type::query));
  write_field(header::server_id_offset, server_id);
  write_field(header::event_size_offset, static_cast<std::uint32_t>(size));
  write_field(header::next_event_position_offset, std::uint32_t{0U});
  write_field(header::flags_offset, std::uint16_t{0U});
  write_crc(result);
  return result;
}

// the GTID event of a transaction, whose transaction_length (which counts
// the GTID event itself, whose size depends on that length) is consistent
// with the sizes of the other events
[[nodiscard]] events::event_storage
make_gtid_event(const source_transaction &transaction) {
  std::size_t other_events_size{0U};
  for (const auto size : transaction.other_event_sizes) {
    other_events_size += size;
  }
  const binsrv::gtids::uuid uuid{uuid_pool.at(transaction.uuid_index)};
  const auto timestamp{util::microseconds_to_high_resolution_time_point(
      1700000000000000ULL)};
  const util::ctime_timestamp header_timestamp{1700000000};

  std::uint64_t transaction_length{other_events_size};
  for (std::size_t iteration{0U}; iteration < 10U; ++iteration) {
    events::event_storage buffer;
    std::size_t event_size{};
    if (transaction.tagged) {
      const events::generic_body<code_type::gtid_tagged_log> body{
          events::gtid_log_flag_set{},
          uuid,
          transaction.gno,
          binsrv::gtids::tag{tag_pool.at(transaction.tag_index)},
          transaction.last_committed,
          transaction.sequence_number,
          timestamp,
          std::nullopt,
          transaction_length,
          server_version,
          std::nullopt,
          std::nullopt};
      event_size = events::event::create_event<code_type::gtid_tagged_log>(
                       0U, header_timestamp, server_id, {}, {}, body, true,
                       buffer)
                       .calculate_encoded_size();
    } else {
      const events::generic_post_header<code_type::gtid_log> post_header{
          events::gtid_log_flag_set{},
          uuid,
          transaction.gno,
          events::gtid_log_post_header::known_logical_ts_code,
          transaction.last_committed,
          transaction.sequence_number};
      const events::generic_body<code_type::gtid_log> body{
          events::gtid_log_body{timestamp, std::nullopt, transaction_length,
                                server_version, std::nullopt, std::nullopt}};
      event_size =
          events::event::create_event<code_type::gtid_log>(
              0U, header_timestamp, server_id, {}, post_header, body, true,
              buffer)
              .calculate_encoded_size();
    }
    if (transaction_length == event_size + other_events_size) {
      return buffer;
    }
    transaction_length = event_size + other_events_size;
  }
  throw std::logic_error{"transaction_length did not converge"};
}

// ---------------------------------------------------------------------------
// checks shared by the properties
// ---------------------------------------------------------------------------

// common header fields that rewriting must not change
void require_same_common_header(const events::event &original,
                                const events::event &rewritten,
                                const std::string &label) {
  const auto &original_header{original.get_common_header()};
  const auto &rewritten_header{rewritten.get_common_header()};
  require(original_header.get_timestamp_raw() ==
                  rewritten_header.get_timestamp_raw() &&
              original_header.get_type_code() ==
                  rewritten_header.get_type_code() &&
              original_header.get_server_id_raw() ==
                  rewritten_header.get_server_id_raw() &&
              original_header.get_flags_raw() ==
                  rewritten_header.get_flags_raw(),
          label + "a common header field other than event_size / "
                  "next_event_position changed");
}

// position and size fields of a relocated event
void require_relocated(const events::event_view &rewritten_v,
                       std::uint64_t offset, const std::string &label) {
  const auto header_v{rewritten_v.get_common_header_view()};
  require(header_v.get_event_size_raw() == rewritten_v.get_total_size(),
          label + "event_size " + std::to_string(header_v.get_event_size_raw()) +
              " instead of " + std::to_string(rewritten_v.get_total_size()));
  require(header_v.get_next_event_position_raw() ==
              offset + rewritten_v.get_total_size(),
          label + "next_event_position " +
              std::to_string(header_v.get_next_event_position_raw()) +
              " instead of " +
              std::to_string(offset + rewritten_v.get_total_size()));
}

// the parts of a QUERY event between the common header and the footer must
// be copied unchanged
void require_same_payload(util::const_byte_span original,
                          util::const_byte_span rewritten,
                          std::size_t original_footer_size,
                          std::size_t rewritten_footer_size,
                          const std::string &label) {
  const auto original_payload{original.subspan(
      header::size_in_bytes,
      std::size(original) - header::size_in_bytes - original_footer_size)};
  const auto rewritten_payload{rewritten.subspan(
      header::size_in_bytes,
      std::size(rewritten) - header::size_in_bytes - rewritten_footer_size)};
  require(std::ranges::equal(original_payload, rewritten_payload),
          label + "the event content changed");
}

} // anonymous namespace

// ---------------------------------------------------------------------------
// materialization
// ---------------------------------------------------------------------------

BOOST_AUTO_TEST_CASE(RewriterMaterializationKeepsContent) {
  run_property([](hegel::TestCase &tc) {
    const auto size{tc.draw("size", gs::integers<std::size_t>(
                                        {.min_value = min_other_event_size,
                                         .max_value = max_other_event_size}))};
    const auto source_has_checksum{tc.draw("source_has_checksum",
                                           gs::booleans())};
    const auto mode{tc.draw(
        "mode", gs::sampled_from({events::materialization_type::force_add_checksum,
                                  events::materialization_type::force_remove_checksum,
                                  events::materialization_type::leave_checksum_as_is}))};
    const auto relocate_offset{tc.draw(
        "relocate_offset",
        gs::one_of({gs::just(std::optional<std::uint32_t>{}),
                    gs::integers<std::uint32_t>({.min_value = 4U,
                                                 .max_value = 1U << 30U})
                        .map([](std::uint32_t value) {
                          return std::optional<std::uint32_t>{value};
                        })}))};

    // a source event with or without a footer
    auto source{make_other_event(size, 1U)};
    if (!source_has_checksum) {
      source.resize(size - footer_size);
      util::byte_span size_field{
          std::next(std::data(source),
                    static_cast<std::ptrdiff_t>(header::event_size_offset)),
          sizeof(std::uint32_t)};
      util::insert_fixed_int_to_byte_span(
          size_field, static_cast<std::uint32_t>(std::size(source)));
    }
    const auto source_context{make_context(source_has_checksum)};
    const events::event_view source_v{*source_context,
                                      util::const_byte_span{source}};

    events::event_storage buffer;
    const events::event_view result_v{
        relocate_offset.has_value()
            ? events::rewriter::materialize_and_relocate(source_v, buffer, mode,
                                                         *relocate_offset)
            : events::rewriter::materialize(source_v, buffer, mode)};

    const bool result_has_checksum{
        mode == events::materialization_type::force_add_checksum ||
        (mode == events::materialization_type::leave_checksum_as_is &&
         source_has_checksum)};
    // parsing the result back with the matching footer expectation verifies
    // its size field and (when present) its checksum
    const auto result_context{make_context(result_has_checksum)};
    const events::event_view parsed_v{*result_context,
                                      util::const_byte_span{buffer}};
    require(parsed_v.has_footer() == result_has_checksum,
            "the result footer does not match the checksum mode");
    require(parsed_v.get_total_size() ==
                std::size(source) - (source_has_checksum ? footer_size : 0U) +
                    (result_has_checksum ? footer_size : 0U),
            "the result has an unexpected size");
    require_same_payload(util::const_byte_span{source},
                         util::const_byte_span{buffer},
                         source_has_checksum ? footer_size : 0U,
                         result_has_checksum ? footer_size : 0U, "");
    require_same_common_header(events::event{source_v},
                               events::event{parsed_v}, "");
    if (relocate_offset.has_value()) {
      require_relocated(parsed_v, *relocate_offset, "");
    } else {
      require(parsed_v.get_common_header_view().get_next_event_position_raw() ==
                  source_v.get_common_header_view()
                      .get_next_event_position_raw(),
              "materialize() changed next_event_position");
    }
  });
}

// ---------------------------------------------------------------------------
// rewriting a stream of transactions
// ---------------------------------------------------------------------------

BOOST_AUTO_TEST_CASE(RewriterRenumbersTransactionsSafely) {
  run_property([](hegel::TestCase &tc) {
    const auto transactions{tc.draw("transactions", source_transactions())};
    // the collector rotates to a new local binlog at a transaction boundary
    // once 'rewrite.file_size' is reached; numbering restarts there
    const auto file_size{tc.draw(
        "file_size", gs::integers<std::size_t>({.min_value = 100U,
                                                .max_value = 3000U}))};
    const auto context_ptr{make_context(true)};
    const auto &context{*context_ptr};

    struct rewritten_transaction {
      std::size_t local_file;
      seq_no_t sequence_number;
      seq_no_t last_committed;
    };
    std::vector<rewritten_transaction> rewritten;

    std::size_t local_file{0U};
    std::uint64_t offset{magic_size};
    // driven as collector_context does (PBS-180): a new local binlog at
    // 'rewrite.file_size', a new remote binlog when the source rotates
    events::transaction_dependency_translator translator;
    translator.continue_from(0U);
    std::uint64_t event_seed{0U};
    for (std::size_t index{0U}; index < std::size(transactions); ++index) {
      const auto &transaction{transactions[index]};
      const auto label{"transaction " + std::to_string(index + 1U) + ": "};
      if (index != 0U &&
          transaction.source_binlog != transactions[index - 1U].source_binlog) {
        translator.start_remote_binlog();
      }
      if (offset >= file_size) {
        ++local_file;
        offset = magic_size;
        translator.start_local_binlog();
      }
      const auto transaction_start{offset};

      // the GTID event
      const auto gtid_source{make_gtid_event(transaction)};
      const events::event_view gtid_source_v{
          context, util::const_byte_span{gtid_source}};
      events::event_storage gtid_buffer;
      [[maybe_unused]] const events::event_view gtid_rewritten_v{
          events::rewriter::rewrite(translator, gtid_source_v, gtid_buffer,
                                    offset)};
      const events::event_view gtid_parsed_v{
          context, util::const_byte_span{gtid_buffer}};
      require_relocated(gtid_parsed_v, offset, label + "GTID event: ");
      const events::event gtid_original{gtid_source_v};
      const events::event gtid_rewritten{gtid_parsed_v};
      require_same_common_header(gtid_original, gtid_rewritten,
                                 label + "GTID event: ");

      seq_no_t new_sequence_number{};
      seq_no_t new_last_committed{};
      std::uint64_t transaction_length{};
      if (transaction.tagged) {
        auto expected{gtid_original.get_body<code_type::gtid_tagged_log>()};
        const auto &actual{
            gtid_rewritten.get_body<code_type::gtid_tagged_log>()};
        new_sequence_number = actual.get_sequence_number();
        new_last_committed = actual.get_last_committed();
        transaction_length = actual.get_transaction_length_raw();
        expected.set_sequence_number(new_sequence_number);
        expected.set_last_committed(new_last_committed);
        expected.set_transaction_length_raw(transaction_length);
        require(expected == actual,
                label + "a GTID_TAGGED_LOG field other than sequence_number "
                        "/ last_committed / transaction_length changed");
      } else {
        auto expected{
            gtid_original.get_post_header<code_type::gtid_log>()};
        const auto &actual{
            gtid_rewritten.get_post_header<code_type::gtid_log>()};
        new_sequence_number = actual.get_sequence_number();
        new_last_committed = actual.get_last_committed();
        expected.set_sequence_number(new_sequence_number);
        expected.set_last_committed(new_last_committed);
        require(expected == actual,
                label + "a GTID_LOG post header field other than "
                        "sequence_number / last_committed changed");
        require(gtid_original.get_body<code_type::gtid_log>() ==
                    gtid_rewritten.get_body<code_type::gtid_log>(),
                label + "the GTID_LOG body changed");
        transaction_length = gtid_rewritten.get_body<code_type::gtid_log>()
                                 .get_transaction_length_raw();
      }
      offset += gtid_parsed_v.get_total_size();

      // the other events of the transaction
      for (std::size_t event_index{0U};
           event_index < std::size(transaction.other_event_sizes);
           ++event_index) {
        const auto event_label{label + describe_event(event_index + 1U)};
        const auto source{make_other_event(
            transaction.other_event_sizes[event_index], event_seed++)};
        const events::event_view source_v{context,
                                          util::const_byte_span{source}};
        events::event_storage buffer;
        [[maybe_unused]] const events::event_view rewritten_v{
            events::rewriter::rewrite(translator, source_v, buffer,
                                      offset)};
        const events::event_view parsed_v{context,
                                          util::const_byte_span{buffer}};
        require_relocated(parsed_v, offset, event_label);
        require_same_common_header(events::event{source_v},
                                   events::event{parsed_v}, event_label);
        require_same_payload(util::const_byte_span{source},
                             util::const_byte_span{buffer}, footer_size,
                             footer_size, event_label);
        offset += parsed_v.get_total_size();
      }

      require(transaction_length == offset - transaction_start,
              label + "transaction_length " +
                  std::to_string(transaction_length) +
                  " does not match the transaction size " +
                  std::to_string(offset - transaction_start));

      // numbering
      const seq_no_t expected_sequence_number{
          rewritten.empty() || rewritten.back().local_file != local_file
              ? 1U
              : rewritten.back().sequence_number + 1U};
      require(new_sequence_number == expected_sequence_number,
              label + "sequence_number " + std::to_string(new_sequence_number) +
                  " instead of " + std::to_string(expected_sequence_number));
      require(new_last_committed < new_sequence_number,
              label + "last_committed " + std::to_string(new_last_committed) +
                  " is not below sequence_number " +
                  std::to_string(new_sequence_number));

      // dependencies: every earlier transaction of this local file that
      // this one waited for on the source must be covered by last_committed
      for (std::size_t earlier{0U}; earlier < index; ++earlier) {
        const auto &earlier_source{transactions[earlier]};
        const auto &earlier_local{rewritten[earlier]};
        if (earlier_local.local_file != local_file) {
          continue;
        }
        const bool waited_for{
            earlier_source.source_binlog < transaction.source_binlog ||
            earlier_source.sequence_number <= transaction.last_committed};
        require(!waited_for ||
                    earlier_local.sequence_number <= new_last_committed,
                label + "last_committed " + std::to_string(new_last_committed) +
                    " no longer covers transaction " +
                    std::to_string(earlier + 1U) + " (local sequence_number " +
                    std::to_string(earlier_local.sequence_number) +
                    "), which it depended on in the source");
      }
      rewritten.push_back({.local_file = local_file,
                           .sequence_number = new_sequence_number,
                           .last_committed = new_last_committed});
    }
  });
}

// fixed cases at the rewriter's limits (gaps found by mutation testing,
// extra/qa/mull): a transaction that holds only its GTID_TAGGED_LOG event
// (transaction_length equal to the event size) is rewritten, and a GTID
// event whose last_committed equals its sequence_number is refused
BOOST_AUTO_TEST_CASE(RewriterLimitsOfTransactionLengthAndLogicalClock) {
  const auto context_ptr{make_context(true)};
  const auto &context{*context_ptr};
  for (const bool tagged : {false, true}) {
    const source_transaction alone{.tagged = tagged,
                                   .uuid_index = 0U,
                                   .tag_index = 0U,
                                   .gno = 1U,
                                   .source_binlog = 0U,
                                   .sequence_number = 1U,
                                   .last_committed = 0U,
                                   .other_event_sizes = {}};
    const auto source{make_gtid_event(alone)};
    const events::event_view source_v{context, util::const_byte_span{source}};
    events::event_storage buffer;
    events::transaction_dependency_translator translator;
    BOOST_TEST_INFO("tagged " << tagged);
    BOOST_CHECK_NO_THROW(static_cast<void>(
        events::rewriter::rewrite(translator, source_v, buffer, magic_size)));

    auto invalid{alone};
    invalid.sequence_number = 2U;
    invalid.last_committed = 2U;
    const auto invalid_source{make_gtid_event(invalid)};
    const events::event_view invalid_v{context,
                                       util::const_byte_span{invalid_source}};
    events::event_storage invalid_buffer;
    events::transaction_dependency_translator invalid_translator;
    BOOST_TEST_INFO("tagged " << tagged);
    BOOST_CHECK_THROW(static_cast<void>(events::rewriter::rewrite(
                          invalid_translator, invalid_v, invalid_buffer,
                          magic_size)),
                      std::logic_error);
  }
}

// ---------------------------------------------------------------------------
// the collector's rewrite flow and FORMAT_DESCRIPTION materialization
// (findings of Tomislav's suite)
// ---------------------------------------------------------------------------

namespace {

[[nodiscard]] events::event_storage
make_rotate_event(bool artificial, std::uint32_t offset,
                  std::uint32_t binlog_number, bool with_checksum) {
  events::event_storage buffer;
  // an artificial ROTATE has a zero timestamp (and create_event() gives it
  // a zero next_event_position)
  events::common_header_flag_set flags{};
  if (artificial) {
    flags |= events::common_header_flag_type::artificial;
  }
  [[maybe_unused]] const auto rotate{
      events::event::create_event<code_type::rotate>(
          offset,
          artificial ? util::ctime_timestamp{}
                     : util::ctime_timestamp{1700000000},
          server_id, flags,
          events::generic_post_header<code_type::rotate>{
              events::magic_binlog_offset},
          events::generic_body<code_type::rotate>{
              events::composite_binlog_name{"binlog", binlog_number}},
          with_checksum, buffer)};
  return buffer;
}

// a FORMAT_DESCRIPTION event, which always has a footer, announcing CRC32 or
// no checksums
[[nodiscard]] events::event_storage
make_format_description_event(std::uint32_t offset, bool checksum_algorithm) {
  events::event_storage buffer;
  [[maybe_unused]] const auto format_description{
      events::event::create_event<code_type::format_description>(
          offset, util::ctime_timestamp{1700000000}, server_id, {},
          events::generic_post_header<code_type::format_description>{
              events::default_binlog_version, server_version,
              util::ctime_timestamp{1700000000},
              events::default_common_header_length,
              events::reader_context::get_hardcoded_post_header_lengths(
                  server_version.get_encoded())},
          events::generic_body<code_type::format_description>{
              checksum_algorithm ? events::checksum_algorithm_type::crc32
                                 : events::checksum_algorithm_type::off},
          true, buffer)};
  return buffer;
}

[[nodiscard]] events::event_storage
make_previous_gtids_event(std::uint32_t offset, bool with_checksum) {
  events::event_storage buffer;
  [[maybe_unused]] const auto previous_gtids{
      events::event::create_event<code_type::previous_gtids_log>(
          offset, util::ctime_timestamp{1700000000}, server_id, {}, {},
          events::generic_body<code_type::previous_gtids_log>{
              binsrv::gtids::gtid_set{}},
          with_checksum, buffer)};
  return buffer;
}

struct source_stream_event {
  events::event_storage bytes;
  bool last_of_transaction;
};

// what a CRC32 source sends from the start of its first binlog: for every
// source binlog an artificial ROTATE, FORMAT_DESCRIPTION and
// PREVIOUS_GTIDS_LOG, its transactions, and a closing ROTATE before the
// next binlog
[[nodiscard]] std::vector<source_stream_event>
make_source_stream(const std::vector<source_transaction> &transactions) {
  std::vector<source_stream_event> result;
  std::uint64_t event_seed{0U};
  for (std::size_t index{0U}; index < std::size(transactions); ++index) {
    const auto &transaction{transactions[index]};
    const auto binlog_number{
        static_cast<std::uint32_t>(transaction.source_binlog + 1U)};
    if (index == 0U ||
        transaction.source_binlog != transactions[index - 1U].source_binlog) {
      if (index != 0U) {
        result.push_back(
            {.bytes = make_rotate_event(false, 0U, binlog_number, true),
             .last_of_transaction = false});
      }
      result.push_back(
          {.bytes = make_rotate_event(true, 0U, binlog_number, true),
           .last_of_transaction = false});
      const auto format_description{make_format_description_event(
          static_cast<std::uint32_t>(magic_size), true)};
      result.push_back(
          {.bytes = format_description, .last_of_transaction = false});
      result.push_back({.bytes = make_previous_gtids_event(
                            static_cast<std::uint32_t>(
                                magic_size + std::size(format_description)),
                            true),
                        .last_of_transaction = false});
    }
    result.push_back({.bytes = make_gtid_event(transaction),
                      .last_of_transaction =
                          transaction.other_event_sizes.empty()});
    for (std::size_t event_index{0U};
         event_index < std::size(transaction.other_event_sizes);
         ++event_index) {
      result.push_back(
          {.bytes = make_other_event(
               transaction.other_event_sizes[event_index], event_seed++),
           .last_of_transaction =
               event_index + 1U == std::size(transaction.other_event_sizes)});
    }
  }
  return result;
}

} // anonymous namespace

// A model of operations::collector_context in the rewrite mode (GTID
// replication; receive_binlog_events() and rewrite_and_process_binlog_event()):
// - one reader_context per connection, created with
//   'replication.verify_checksum' on an empty storage, and every received
//   event is viewed with it before anything else is done;
// - source ROTATE / FORMAT_DESCRIPTION / PREVIOUS_GTIDS_LOG / STOP events are
//   skipped (an artificial ROTATE starts a new remote logical clock);
// - before the first transaction event (fresh context), and at a transaction
//   boundary once 'rewrite.file_size' is reached, a local ROTATE (not for the
//   first file), ROTATE(artificial), FORMAT_DESCRIPTION (CRC32) and
//   PREVIOUS_GTIDS_LOG are generated with the context's footer expectation,
//   as operations::generate_*_event() do, and processed;
// - every other event is rewritten at the local position and processed.
// The context must accept everything (otherwise fetch / pull stops), with
// verify_checksum on and off, and report a boundary after every transaction
// (Tomislav PBT-022, PBS-181: with verify_checksum off the first source GTID
// event is viewed without its footer, before the generated
// FORMAT_DESCRIPTION turns footers on, and its CRC32 is taken for body).
BOOST_AUTO_TEST_CASE(RewriterCollectorFlowAcceptsSourceStream) {
  run_property([](hegel::TestCase &tc) {
    const auto transactions{tc.draw("transactions", source_transactions())};
    tc.assume(!transactions.empty());
    const auto verify_checksum{tc.draw("verify_checksum", gs::booleans())};
    const auto file_size{tc.draw(
        "file_size", gs::integers<std::size_t>({.min_value = 100U,
                                                .max_value = 3000U}))};
    const auto source{make_source_stream(transactions)};

    events::reader_context context{server_version.get_encoded(),
                                   verify_checksum,
                                   binsrv::replication_mode_type::gtid, "",
                                   0U};
    const auto process{[&context](const events::event_view &event_v) {
      [[maybe_unused]] const auto info_only{
          context.process_event_view(event_v)};
    }};
    events::transaction_dependency_translator translator;
    translator.continue_from(0U);
    std::uint64_t position{0U};
    std::uint32_t local_binlog_number{0U};

    for (std::size_t index{0U}; index < std::size(source); ++index) {
      const auto label{"source " + describe_event(index)};
      try {
        const events::event_view source_v{
            context, util::const_byte_span{source[index].bytes}};
        const auto header_v{source_v.get_common_header_view()};
        const auto code{header_v.get_type_code()};
        if (code == code_type::format_description ||
            code == code_type::previous_gtids_log ||
            code == code_type::rotate || code == code_type::stop) {
          if (code == code_type::rotate &&
              header_v.get_flags().has_element(
                  events::common_header_flag_type::artificial) &&
              !context.is_fresh()) {
            translator.start_remote_binlog();
          }
          continue;
        }

        if (context.is_fresh() || (context.is_at_transaction_boundary() &&
                                   position >= file_size)) {
          if (!context.is_fresh()) {
            translator.start_local_binlog();
            const auto rotate{make_rotate_event(
                false, static_cast<std::uint32_t>(position),
                local_binlog_number + 1U, context.is_footer_expected())};
            process(events::event_view{context, util::const_byte_span{rotate}});
          }
          ++local_binlog_number;
          const auto artificial_rotate{
              make_rotate_event(true, static_cast<std::uint32_t>(magic_size),
                                local_binlog_number,
                                context.is_footer_expected())};
          process(events::event_view{context,
                                     util::const_byte_span{artificial_rotate}});
          const auto format_description{make_format_description_event(
              static_cast<std::uint32_t>(magic_size), true)};
          process(events::event_view{
              context, util::const_byte_span{format_description}});
          position = magic_size + std::size(format_description);
          const auto previous_gtids{make_previous_gtids_event(
              static_cast<std::uint32_t>(position), true)};
          process(events::event_view{context,
                                     util::const_byte_span{previous_gtids}});
          position += std::size(previous_gtids);
        }

        events::event_storage buffer;
        const events::event_view rewritten_v{
            events::rewriter::rewrite(translator, source_v, buffer, position)};
        process(rewritten_v);
        position += rewritten_v.get_total_size();
      } catch (const std::exception &e) {
        throw std::runtime_error{
            label + "the rewrite flow rejected a valid source stream " +
            "(verify_checksum " + (verify_checksum ? "on" : "off") +
            "): " + e.what()};
      }
      if (source[index].last_of_transaction) {
        require(context.is_at_transaction_boundary(),
                label + "no transaction boundary after the last event of a "
                        "transaction");
      }
    }
  });
}

// a FORMAT_DESCRIPTION event always has a footer (event_view expects one
// whatever its checksum_algorithm says), so materializing it in any mode,
// force_remove_checksum included, keeps it as it is (Tomislav PBT-088;
// latent: no caller materializes a FORMAT_DESCRIPTION that way today)
BOOST_AUTO_TEST_CASE(RewriterMaterializedFormatDescriptionKeepsItsFooter) {
  run_property([](hegel::TestCase &tc) {
    const auto checksum_algorithm{
        tc.draw("checksum_algorithm", gs::booleans())};
    const auto mode{tc.draw(
        "mode",
        gs::sampled_from({events::materialization_type::force_add_checksum,
                          events::materialization_type::force_remove_checksum,
                          events::materialization_type::leave_checksum_as_is}))};
    const auto source{make_format_description_event(
        static_cast<std::uint32_t>(magic_size), checksum_algorithm)};
    const auto context{make_context(checksum_algorithm)};
    const events::event_view source_v{*context, util::const_byte_span{source}};

    events::event_storage buffer;
    std::string error;
    try {
      [[maybe_unused]] const events::event_view result_v{
          events::rewriter::materialize(source_v, buffer, mode)};
      [[maybe_unused]] const events::event_view parsed_v{
          *context, util::const_byte_span{buffer}};
    } catch (const std::exception &e) {
      error = e.what();
    }
    require(error.empty(),
            "the materialized FORMAT_DESCRIPTION event (" +
                std::to_string(std::size(source)) + " -> " +
                std::to_string(std::size(buffer)) +
                " bytes) cannot be parsed: " + error);
    require(std::ranges::equal(source, buffer),
            "the materialized FORMAT_DESCRIPTION event differs from the "
            "original (" +
                std::to_string(std::size(source)) + " -> " +
                std::to_string(std::size(buffer)) + " bytes)");
  });
}

// ---------------------------------------------------------------------------
// the logical clock translator against a reference (PBS-180)
// ---------------------------------------------------------------------------

// The contract of transaction_dependency_translator, written down
// independently of its implementation:
// - local sequence_numbers count from 1 in every local binlog, and go on
//   from the last written one after a reconnect (continue_from());
// - within one remote binlog and one local binlog, the "segment" is the
//   longest run of the last mapped transactions whose remote
//   sequence_numbers are consecutive; a last_committed that points into the
//   segment is translated exactly (to the local sequence_number of the last
//   segment transaction it covers), one that points before it becomes the
//   local transaction preceding the segment (the safe, conservative
//   answer), and with no segment at all the transaction depends on the
//   local one before it;
// - remote sequence_numbers must increase within a remote binlog (also
//   across a local rotation), and last_committed must be below
//   sequence_number; map() refuses anything else and changes nothing.
// RewriterRenumbersTransactionsSafely checks that the translation never
// claims independence the source did not have; this checks that it does not
// lose the parallelism it did have either (mutation testing found that no
// test told an exact translation from an over-cautious one).
class reference_translator {
public:
  void continue_from(seq_no_t last_local_seq_no) {
    next_local_ = last_local_seq_no + 1U;
    segment_.clear();
    minimum_remote_ = 0U;
  }
  void start_remote_binlog() {
    segment_.clear();
    minimum_remote_ = 0U;
  }
  void start_local_binlog() {
    next_local_ = 1U;
    segment_.clear();
  }
  [[nodiscard]] std::optional<events::transaction_dependency_pair>
  map(const events::transaction_dependency_pair &remote) {
    if (remote.dependency >= remote.seq_no ||
        remote.seq_no < minimum_remote_) {
      return std::nullopt;
    }
    events::transaction_dependency_pair local{.seq_no = next_local_,
                                              .dependency = next_local_ - 1U};
    if (!segment_.empty()) {
      const auto &first{segment_.front()};
      if (remote.dependency >= first.remote) {
        // the last segment transaction the dependency covers
        auto covered{first.local};
        for (const auto &entry : segment_) {
          if (entry.remote <= remote.dependency) {
            covered = entry.local;
          }
        }
        local.dependency = covered;
      } else {
        local.dependency = first.local - 1U;
      }
    }
    if (segment_.empty() || segment_.back().remote + 1U != remote.seq_no) {
      segment_.clear();
    }
    segment_.push_back({.remote = remote.seq_no, .local = local.seq_no});
    ++next_local_;
    minimum_remote_ = remote.seq_no + 1U;
    return local;
  }
  [[nodiscard]] seq_no_t last_local() const { return next_local_ - 1U; }

private:
  struct mapped_pair {
    seq_no_t remote;
    seq_no_t local;
  };
  std::vector<mapped_pair> segment_;
  seq_no_t next_local_{1U};
  seq_no_t minimum_remote_{0U};
};

BOOST_AUTO_TEST_CASE(TranslatorMapsLogicalClockAsItsContractSays) {
  run_property([](hegel::TestCase &tc) {
    events::transaction_dependency_translator translator;
    reference_translator reference;
    const auto first_local{tc.draw(
        "first_local", gs::integers<seq_no_t>({.min_value = 0U,
                                               .max_value = 5U}))};
    translator.continue_from(first_local);
    reference.continue_from(first_local);
    seq_no_t last_remote{0U};
    const auto steps{tc.draw(
        "steps", gs::integers<std::size_t>({.min_value = 1U,
                                            .max_value = 40U}))};
    for (std::size_t step{0U}; step < steps; ++step) {
      const auto label{"step " + std::to_string(step + 1U) + ": "};
      const auto kind{tc.draw(
          "kind", gs::integers<int>({.min_value = 0, .max_value = 99}))};
      if (kind < 6) {
        translator.start_remote_binlog();
        reference.start_remote_binlog();
        last_remote = 0U;
        continue;
      }
      if (kind < 12) {
        translator.start_local_binlog();
        reference.start_local_binlog();
        continue;
      }
      if (kind < 16) {
        // a reconnect after up to 2 incomplete transactions were discarded
        const auto last{translator.get_last_local_seq_no()};
        const auto discarded{tc.draw(
            "discarded", gs::integers<seq_no_t>(
                             {.min_value = 0U,
                              .max_value = std::min<seq_no_t>(2U, last)}))};
        translator.continue_from(last - discarded);
        reference.continue_from(last - discarded);
        last_remote = 0U;
        continue;
      }
      // a transaction: the next remote sequence_number or a gap of up to 4
      // (now and then one that does not increase), and a last_committed
      // below it (now and then one that is not)
      const auto gap{tc.draw(
          "gap", gs::integers<seq_no_t>({.min_value = 0U,
                                         .max_value = 5U}))};
      const seq_no_t seq_no{gap == 5U ? (last_remote == 0U ? 1U : last_remote)
                                      : last_remote + 1U + gap};
      const auto invalid_dependency{tc.draw(
          "invalid_dependency",
          gs::integers<int>({.min_value = 0, .max_value = 19}))};
      const seq_no_t dependency{
          invalid_dependency == 0
              ? seq_no
              : tc.draw("dependency",
                        gs::integers<seq_no_t>({.min_value = 0U,
                                                .max_value = seq_no - 1U}))};
      const events::transaction_dependency_pair remote{
          .seq_no = seq_no, .dependency = dependency};
      const auto expected{reference.map(remote)};
      std::optional<events::transaction_dependency_pair> actual;
      try {
        actual = translator.map(remote);
      } catch (const std::logic_error &) {
        actual.reset();
      }
      const auto describe{[](const auto &value) {
        return value.has_value()
                   ? "(" + std::to_string(value->seq_no) + ", " +
                         std::to_string(value->dependency) + ")"
                   : std::string{"refused"};
      }};
      require(actual == expected,
              label + "remote (" + std::to_string(seq_no) + ", " +
                  std::to_string(dependency) + ") mapped to " +
                  describe(actual) + ", the contract says " +
                  describe(expected));
      if (expected.has_value()) {
        last_remote = seq_no;
      }
      require(translator.get_last_local_seq_no() == reference.last_local(),
              label + "the last local sequence_number is " +
                  std::to_string(translator.get_last_local_seq_no()) +
                  ", the contract says " +
                  std::to_string(reference.last_local()));
    }
  });
}

// a GTID event from a source without checksums gets the footer and an event
// size that counts it (mutation testing: no test rewrote such an event)
BOOST_AUTO_TEST_CASE(RewriterGtidEventWithoutChecksumGetsItsSize) {
  run_property([](hegel::TestCase &tc) {
    const auto transactions{tc.draw("transactions", source_transactions())};
    if (transactions.empty()) {
      return;
    }
    auto transaction{transactions.front()};
    transaction.tagged = tc.draw("tagged", gs::booleans());
    auto source{make_gtid_event(transaction)};
    source.resize(std::size(source) - footer_size);
    util::byte_span size_field{
        std::next(std::data(source),
                  static_cast<std::ptrdiff_t>(header::event_size_offset)),
        sizeof(std::uint32_t)};
    util::insert_fixed_int_to_byte_span(
        size_field, static_cast<std::uint32_t>(std::size(source)));
    const auto source_context{make_context(false)};
    const events::event_view source_v{*source_context,
                                      util::const_byte_span{source}};

    events::transaction_dependency_translator translator;
    translator.continue_from(0U);
    events::event_storage buffer;
    [[maybe_unused]] const events::event_view rewritten_v{
        events::rewriter::rewrite(translator, source_v, buffer, magic_size)};
    // an untagged GTID event has fixed-width fields: it grows by the footer
    // only; a tagged one is re-encoded with variable-length fields and its
    // transaction_length may cross an encoding boundary, so it may grow
    // more (in production 'rewrite' refuses sources without checksums, so
    // the transaction_length this path computes - which does not count the
    // footers added to the later events - is never written); renumbered
    // from a large source sequence_number it shrinks, and only the size
    // field check below applies
    if (transaction.tagged) {
      require(transaction.sequence_number != 1U ||
                  std::size(buffer) >= std::size(source) + footer_size,
              "the rewritten tagged event has " +
                  std::to_string(std::size(buffer)) + " bytes, at least " +
                  std::to_string(std::size(source) + footer_size) +
                  " expected");
    } else {
      require(std::size(buffer) == std::size(source) + footer_size,
              "the rewritten event has " + std::to_string(std::size(buffer)) +
                  " bytes, expected " +
                  std::to_string(std::size(source) + footer_size));
    }
    // parsing it back as an event with a checksum checks its size field and
    // its CRC
    const auto result_context{make_context(true)};
    const events::event_view parsed_v{*result_context,
                                      util::const_byte_span{buffer}};
    require(parsed_v.get_total_size() == std::size(buffer),
            "the event size field (" +
                std::to_string(parsed_v.get_total_size()) +
                ") does not count the added footer (" +
                std::to_string(std::size(buffer)) + " bytes)");
  });
}
