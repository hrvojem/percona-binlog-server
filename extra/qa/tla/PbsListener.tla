----------------------------- MODULE PbsListener -----------------------------
(***************************************************************************)
(* The replication listener of 'pull' reading the storage while the        *)
(* collector writes it (position mode).                                   *)
(* Code: src/minimysql/network_service.cpp (the dump loop: a 500 ms poll    *)
(* while 'waiting'), src/operations/sender_context.cpp,                    *)
(* sender_single_file_context.cpp (populate_preamble, populate_event_block),*)
(* src/binsrv/storage.cpp (write_event: checkpoints at transaction         *)
(* boundaries, close_binlog), storage_core.cpp (open_binlog,               *)
(* fetch_event_block: a reader sees a binlog up to its flushed size; at    *)
(* that size the last binlog is 'active' (wait), any other is finished).  *)
(*                                                                         *)
(* Collector: a binlog is created with the magic payload only (it becomes  *)
(* the last binlog, so the previous one is finished for readers); its      *)
(* FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG, the transactions and the     *)
(* closing ROTATE are buffered. The reader context marks a transaction     *)
(* boundary only after a transaction or a ROTATE, so a checkpoint flushes  *)
(* up to the last of those: the preamble goes out with the first           *)
(* transaction or the ROTATE, never alone (checked against the binary:     *)
(* with checkpoint_size "1" and every fsync slowed by 30 ms the two        *)
(* preamble events are still processed 0.3 ms apart). close_binlog()       *)
(* flushes up to the last boundary and drops the rest.                     *)
(*                                                                         *)
(* SourceCrashAfterRotate (ticket 6's trigger): the source is killed after *)
(* a rotation, before any transaction in the new binlog; on the reconnect  *)
(* it sends that binlog's preamble and then an artificial ROTATE to the    *)
(* binlog it created at start-up: the collector closes the binlog with     *)
(* only the unflushable preamble buffered, which is dropped, and creates   *)
(* the next one. The closed binlog stays the binlog magic only.            *)
(*                                                                         *)
(* Reader (one replica's dump, blocking): from the first binlog, or from   *)
(* (binlog, position) after a reconnect. populate_preamble() reads the     *)
(* binlog's first two events: none flushed -> wait if the binlog is the   *)
(* last one, else "Failed to fetch preamble block from storage" (the       *)
(* session ends; the replica retries from the same place); both -> stream  *)
(* from the position. At the flushed end: wait if the binlog is the last   *)
(* one, else go on to the next binlog.                                     *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS MaxBinlogs, MaxTrx, MaxReconnects, MaxSourceCrashes, MaxKills

Ev(k, id) == [k |-> k, id |-> id]
Max(S) == CHOOSE x \in S : \A y \in S : y <= x

VARIABLES
    stored,     \* binlogs: sequence of flushed event sequences
    buf,        \* the collector's unflushed events (of the last binlog)
    nextId,
    rd,         \* reader phase: "start" | "preamble" | "main" | "error"
    rf, rp,     \* reader: binlog index, next event index (1-based)
    got,        \* events the replica received, in order
    reconnects,
    crashes,
    kills

vars == <<stored, buf, nextId, rd, rf, rp, got, reconnects, crashes, kills>>
wVars == <<stored, buf, nextId, crashes, kills>>
rVars == <<rd, rf, rp, got, reconnects>>

Init ==
    /\ stored = <<<<>>>> /\ buf = <<Ev("fde", 0), Ev("pg", 0)>>
    /\ nextId = 1 /\ crashes = 0 /\ kills = 0
    /\ rd = "start" /\ rf = 0 /\ rp = 0 /\ got = <<>> /\ reconnects = 0

-----------------------------------------------------------------------------
(* Collector.                                                              *)

Last == Len(stored)
InTrx(b) == \E j \in DOMAIN b : b[j].k = "b" /\
              ~\E k \in DOMAIN b : k > j /\ b[k].k = "e"

Trx ==
    /\ nextId <= MaxTrx /\ ~InTrx(buf)
    /\ buf' = buf \o <<Ev("b", nextId), Ev("e", nextId)>>
    /\ nextId' = nextId + 1
    /\ UNCHANGED <<stored, crashes, kills>> /\ UNCHANGED rVars

\* the buffered events up to the last transaction boundary (after a
\* transaction's end or a ROTATE)
Bounds(b) == {k \in DOMAIN b : b[k].k \in {"e", "rot"}}
Flushable(b) == IF Bounds(b) = {} THEN 0 ELSE Max(Bounds(b))

\* a checkpoint after the k-th buffered event, a transaction boundary
Checkpoint ==
    /\ \E k \in Bounds(buf) :
         /\ stored' = [stored EXCEPT ![Last] = @ \o SubSeq(buf, 1, k)]
         /\ buf' = SubSeq(buf, k + 1, Len(buf))
    /\ UNCHANGED <<nextId, crashes, kills>> /\ UNCHANGED rVars

\* the source's ROTATE: stored, flushed, the binlog closed, the next one
\* created (magic payload only) with its preamble buffered
Rotate ==
    /\ Len(stored) < MaxBinlogs /\ ~InTrx(buf)
    /\ stored' = Append([stored EXCEPT ![Last] = @ \o buf \o <<Ev("rot", 0)>>],
                        <<>>)
    /\ buf' = <<Ev("fde", 0), Ev("pg", 0)>>
    /\ UNCHANGED <<nextId, crashes, kills>> /\ UNCHANGED rVars

\* the source killed right after a rotation (ticket 6): the new binlog is
\* closed with only its preamble buffered, which close_binlog() drops
SourceCrashAfterRotate ==
    /\ crashes < MaxSourceCrashes /\ Len(stored) < MaxBinlogs
    /\ \A k \in DOMAIN buf : buf[k].k \in {"fde", "pg"}
    /\ stored' = Append([stored EXCEPT ![Last] = @ \o
                           SubSeq(buf, 1, Flushable(buf))], <<>>)
    /\ buf' = <<Ev("fde", 0), Ev("pg", 0)>>
    /\ crashes' = crashes + 1
    /\ UNCHANGED <<nextId, kills>> /\ UNCHANGED rVars

-----------------------------------------------------------------------------
(* Reader.                                                                 *)

\* check_for_non_empty_and_validate(): the first binlog
Start ==
    /\ rd = "start"
    /\ rd' = "preamble" /\ rf' = 1 /\ rp' = 3
    /\ UNCHANGED <<got, reconnects>> /\ UNCHANGED wVars

\* populate_preamble(): the first two events of binlog rf
Preamble ==
    /\ rd = "preamble"
    /\ LET v == stored[rf] IN
       \/ /\ Len(v) = 0 /\ rf < Last  \* non_active_file_eof: "Failed to
          /\ rd' = "error"           \*  fetch preamble block from storage"
          /\ UNCHANGED <<rf, rp, got>>
       \/ /\ Len(v) = 1             \* never: the preamble is flushed whole
          /\ rd' = "error"
          /\ UNCHANGED <<rf, rp, got>>
       \/ /\ Len(v) >= 2
          /\ rd' = "main"
          /\ UNCHANGED <<rf, rp, got>>
    /\ UNCHANGED reconnects /\ UNCHANGED wVars

\* populate_event_block() / get_event(): the next flushed event, or on to
\* the next binlog at the end of a finished one
Next1 ==
    /\ rd = "main"
    /\ LET v == stored[rf] IN
       IF rp <= Len(v)
       THEN /\ got' = Append(got, v[rp]) /\ rp' = rp + 1
            /\ UNCHANGED <<rd, rf>>
       ELSE /\ rf < Last              \* non_active_file_eof
            /\ rf' = rf + 1 /\ rp' = 3 /\ rd' = "preamble"
            /\ UNCHANGED got
    /\ UNCHANGED reconnects /\ UNCHANGED wVars

\* the replica reconnects from where it is (its I/O thread's position)
Reconnect ==
    /\ rd \in {"preamble", "main"} /\ reconnects < MaxReconnects
    /\ reconnects' = reconnects + 1
    /\ rd' = "preamble"
    /\ UNCHANGED <<rf, rp, got>> /\ UNCHANGED wVars

\* pull killed and started again: the buffer is lost and the source re-sends
\* what was not flushed (the dump resumes at the flushed end of the last
\* binlog); a last binlog holding only the magic gets its preamble again
\* (the dump starts at position 4), one closed by a ROTATE is followed by
\* the next (the source moves on); the listener goes down with pull, so the
\* replica reconnects from where it is
Kill ==
    /\ kills < MaxKills
    /\ kills' = kills + 1
    /\ LET last == stored[Last]
           ids == UNION {{stored[i][k].id :
                            k \in {j \in DOMAIN stored[i] :
                                     stored[i][j].k = "e"}} :
                         i \in DOMAIN stored}
       IN /\ nextId' = Max(ids \cup {0}) + 1
          /\ IF Len(last) > 0 /\ last[Len(last)].k = "rot"
             THEN /\ Len(stored) < MaxBinlogs
                  /\ stored' = Append(stored, <<>>)
                  /\ buf' = <<Ev("fde", 0), Ev("pg", 0)>>
             ELSE /\ UNCHANGED stored
                  /\ buf' = IF Len(last) = 0
                            THEN <<Ev("fde", 0), Ev("pg", 0)>> ELSE <<>>
    /\ rd' = IF rd \in {"preamble", "main"} THEN "preamble" ELSE rd
    /\ UNCHANGED <<rf, rp, got, reconnects, crashes>>

Next == Trx \/ Checkpoint \/ Rotate \/ SourceCrashAfterRotate \/ Start
        \/ Preamble \/ Next1 \/ Reconnect \/ Kill

Fairness == WF_vars(Start) /\ WF_vars(Preamble) /\ WF_vars(Next1)
            /\ WF_vars(Checkpoint)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties.                                                             *)

\* the dump never fails
NoReaderError == rd # "error"

\* what the replica got is the stored stream (without each binlog's
\* preamble) in order
Body(i) == SubSeq(stored[i], 3, Len(stored[i]))
AllBodies == LET F[i \in 0..Len(stored)] ==
                   IF i = 0 THEN <<>> ELSE F[i - 1] \o Body(i)
             IN F[Len(stored)]
GotIsPrefix == /\ Len(got) <= Len(AllBodies)
               /\ got = SubSeq(AllBodies, 1, Len(got))

\* everything flushed reaches the replica
CatchesUp == <>[](rd = "error" \/ got = AllBodies)

=============================================================================
