---------------------------- MODULE PbsStorage ----------------------------
(***************************************************************************)
(* Crash consistency of the Percona Binlog Server storage (src/binsrv/     *)
(* storage.cpp, storage_core.cpp, filesystem_storage_backend.cpp,          *)
(* s3_storage_backend.cpp).                                                *)
(*                                                                         *)
(* One writer (fetch / pull) streams the source's binlogs into storage;    *)
(* a purge_binlogs run may happen while the writer is down. Either may be  *)
(* killed (process exit: the page cache survives) or lose power (only      *)
(* what was fsynced survives) at any step. Every start runs the storage    *)
(* recovery of storage_core::storage_core().                               *)
(*                                                                         *)
(* Data abstraction: a binlog file is a sequence of units; unit i of the   *)
(* source binlog carries the tag i (tag 1 is the magic payload), so a      *)
(* unit stored at the wrong offset is visible as a tag mismatch.          *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Src,        \* the binlog sequence numbers the source serves, in order
    Seqs,       \* every sequence number that may name an object
    Blocks,     \* event blocks per source binlog (flush = one block)
    MaxFaults,  \* kills + power losses
    MaxPurges,
    Backend     \* "fs" or "s3"

MAGIC == 1
FULL  == MAGIC + Blocks
NONE  == 0          \* "no metadata object" (real sizes are >= MAGIC)

Range(s) == {s[i] : i \in DOMAIN s}
Pos(n)   == CHOOSE i \in 1..Len(Src) : Src[i] = n
Min(a, b) == IF a < b THEN a ELSE b

VARIABLES
    vDx, dDx,   \* data files whose directory entry exists (volatile / durable)
    vD,  dD,    \* data file contents (page cache / on disk)
    vM,  dM,    \* binlog metadata: recorded size, NONE if absent
    vIx, dIx,   \* binlog index exists
    vI,  dI,    \* binlog index contents
    vS,  dS,    \* storage metadata exists
    pc, role, recs, cur, size, gc, trunc, faults, purges, committed

vars == <<vDx, dDx, vD, dD, vM, dM, vIx, dIx, vI, dI, vS, dS,
          pc, role, recs, cur, size, gc, trunc, faults, purges, committed>>

FS == Backend = "fs"

Init ==
    /\ vDx = {} /\ dDx = {}
    /\ vD = [n \in Seqs |-> <<>>] /\ dD = vD
    /\ vM = [n \in Seqs |-> NONE] /\ dM = vM
    /\ vIx = FALSE /\ dIx = FALSE /\ vI = <<>> /\ dI = <<>>
    /\ vS = FALSE /\ dS = FALSE
    /\ pc = "down" /\ role = "fetch" /\ recs = <<>> /\ cur = 0 /\ size = 0
    /\ gc = {} /\ trunc = 0 /\ faults = 0 /\ purges = 0
    /\ committed = <<0, 0>>

\* the directory fsync done by every put_object() and remove_objects()
DirSync(xD, xM, xIx, xI, xS) ==
    /\ dDx' = xD /\ dM' = xM /\ dIx' = xIx /\ dI' = xI /\ dS' = xS

-----------------------------------------------------------------------------
(* Recovery: storage_core::storage_core() on the objects as listed.        *)

Metas == {n \in Seqs : vM[n] # NONE}
DGc(S) == {[k |-> "D", n |-> x] : x \in S}
MGc(S) == {[k |-> "M", n |-> x] : x \in S}
Fail(why) == [ok |-> FALSE, why |-> why]
Ok(r, t, g, s) == [ok |-> TRUE, recs |-> r, trunc |-> t, gc |-> g, initS |-> s]

Recover ==
  IF vDx = {} /\ Metas = {} /\ ~vIx /\ ~vS THEN Ok(<<>>, 0, {}, TRUE)
  ELSE IF ~vS THEN Fail("storage is not empty but does not contain metadata")
  ELSE IF ~vIx THEN
    LET names == vDx \cup Metas IN
    IF names = {} THEN Ok(<<>>, 0, {}, FALSE)
    ELSE IF Cardinality(names) = 1 THEN
      LET n == CHOOSE x \in names : TRUE IN
      IF (n \notin vDx \/ Len(vD[n]) <= MAGIC) /\ (vM[n] \in {NONE, MAGIC})
      THEN Ok(<<>>, 0, DGc(vDx) \cup MGc(Metas), FALSE)
      ELSE Fail("storage is not empty but does not contain binlog index")
    ELSE Fail("storage is not empty but does not contain binlog index")
  ELSE
    LET r     == vI
        last  == r[Len(r)]
        nxt   == last + 1
        rotOk == /\ nxt \in Seqs
                 /\ nxt \in vDx \/ vM[nxt] # NONE
                 /\ nxt \notin vDx \/ Len(vD[nxt]) <= MAGIC
                 /\ vM[nxt] \in {NONE, MAGIC}
        rotGc == IF rotOk THEN DGc(vDx \cap {nxt}) \cup MGc(Metas \cap {nxt})
                 ELSE {}
        purGc == DGc({x \in vDx : x < r[1]}) \cup MGc({x \in Metas : x < r[1]})
        all   == rotGc \cup purGc
        remD  == vDx \ {g.n : g \in {h \in all : h.k = "D"}}
        remM  == Metas \ {g.n : g \in {h \in all : h.k = "M"}}
        sizeOk(i) == LET x == r[i] IN
                       \/ vM[x] = Len(vD[x])
                       \/ i = Len(r) /\ vM[x] < Len(vD[x])
    IN
    IF ~(Range(r) \subseteq vDx)
      THEN Fail("binlog index contains a reference to a non-existing object")
    ELSE IF Cardinality(remD) # Len(r)
      THEN Fail("storage contains an object that is not referenced in the binlog index")
    ELSE IF ~(Range(r) \subseteq Metas)
      THEN Fail("missing metadata for a binlog listed in the binlog index")
    ELSE IF \E i \in 1..Len(r) : ~sizeOk(i)
      THEN Fail("binlog size does not match its metadata")
    ELSE IF Cardinality(remM) # Len(r)
      THEN Fail("found metadata for a non-existing binlog")
    ELSE Ok(r, IF vM[last] < Len(vD[last]) THEN last ELSE 0, all, FALSE)

-----------------------------------------------------------------------------
(* Process start: fetch / pull, or purge_binlogs.                          *)

Start(rl) ==
    /\ pc = "down"
    /\ rl = "purge" => purges < MaxPurges
    /\ LET R == Recover IN
       IF ~R.ok
       THEN /\ pc' = "failed"
            /\ PrintT(<<"recovery failed", R.why>>)
            /\ UNCHANGED <<role, recs, gc, trunc, purges>>
       ELSE /\ recs' = R.recs /\ trunc' = R.trunc /\ gc' = R.gc
            /\ role' = rl
            /\ purges' = IF rl = "purge" THEN purges + 1 ELSE purges
            /\ pc' = IF R.initS THEN "init_s" ELSE "rec_trunc"
    /\ UNCHANGED <<vDx, dDx, vD, dD, vM, dM, vIx, dIx, vI, dI, vS, dS,
                   cur, size, faults, committed>>

\* empty storage: save_metadata() (purge mode does not write it)
InitS ==
    /\ pc = "init_s"
    /\ IF role = "fetch" THEN vS' = TRUE /\ DirSync(vDx, vM, vIx, vI, TRUE)
       ELSE UNCHANGED <<vS, dDx, dM, dIx, dI, dS>>
    /\ pc' = "rec_trunc"
    /\ UNCHANGED <<vDx, vD, dD, vM, vIx, vI, role, recs, cur, size, gc, trunc,
                   faults, purges, committed>>

\* recover_binlog_file_size(): resize_object() + fsync
RecTrunc ==
    /\ pc = "rec_trunc"
    /\ IF trunc # 0
       THEN /\ vD' = [vD EXCEPT ![trunc] = SubSeq(vD[trunc], 1, vM[trunc])]
            /\ dD' = [dD EXCEPT ![trunc] = vD'[trunc]]
       ELSE UNCHANGED <<vD, dD>>
    /\ pc' = "rec_gc"
    /\ UNCHANGED <<vDx, dDx, vM, dM, vIx, dIx, vI, dI, vS, dS, role, recs, cur,
                   size, gc, trunc, faults, purges, committed>>

\* do_remove_object() of one object; the fsync comes after the batch
RemoveOne(g) ==
    /\ IF g.k = "D"
       THEN /\ vDx' = vDx \ {g.n}
            /\ UNCHANGED vM
            /\ IF FS THEN UNCHANGED <<dDx, dM>> ELSE dDx' = vDx' /\ UNCHANGED dM
       ELSE /\ vM' = [vM EXCEPT ![g.n] = NONE]
            /\ UNCHANGED vDx
            /\ IF FS THEN UNCHANGED <<dDx, dM>> ELSE dM' = vM' /\ UNCHANGED dDx

RecGc ==
    /\ pc \in {"rec_gc", "p_remove"}
    /\ IF gc # {}
       THEN \E g \in gc : RemoveOne(g) /\ gc' = gc \ {g} /\ pc' = pc
       ELSE /\ UNCHANGED <<vDx, dDx, vM, dM, gc>>
            /\ pc' = IF pc = "rec_gc" THEN "rec_sync" ELSE "p_sync"
    /\ UNCHANGED <<vD, dD, vIx, dIx, vI, dI, vS, dS, role, recs, cur, size,
                   trunc, faults, purges, committed>>

RecSync ==
    /\ pc \in {"rec_sync", "p_sync"}
    /\ DirSync(vDx, vM, vIx, vI, vS)
    /\ pc' = IF pc = "p_sync" THEN "down"
             ELSE IF role = "fetch" THEN "open" ELSE "p_choose"
    /\ UNCHANGED <<vDx, vD, dD, vM, vIx, vI, vS, role, recs, cur, size, gc,
                   trunc, faults, purges, committed>>

-----------------------------------------------------------------------------
(* Streaming.                                                              *)

\* resume: create the first binlog, or reopen the last one for append
Open ==
    /\ pc = "open"
    /\ IF recs = <<>>
       THEN cur' = Src[1] /\ size' = 0 /\ pc' = "create"
       ELSE LET last == recs[Len(recs)] IN
            /\ cur' = last
            /\ size' = vM[last]
            \* open_existing_binlog_file_internal() asserts this
            /\ pc' = IF Len(vD[last]) = vM[last] THEN "write" ELSE "assert"
    /\ UNCHANGED <<vDx, dDx, vD, dD, vM, dM, vIx, dIx, vI, dI, vS, dS, role,
                   recs, gc, trunc, faults, purges, committed>>

\* append one unit at the end of the file (fs: page cache; s3: upload)
AppendUnit(n, tag) ==
    /\ vD' = [vD EXCEPT ![n] = Append(vD[n], tag)]
    /\ vDx' = vDx \cup {n}
    /\ IF FS THEN UNCHANGED <<dD, dDx>> ELSE dD' = vD' /\ dDx' = vDx'

Write ==
    /\ pc = "write"
    /\ IF size < FULL
       THEN /\ AppendUnit(cur, size + 1)
            /\ pc' = IF FS THEN "w_fsync" ELSE "w_meta"
            /\ UNCHANGED cur
       ELSE IF Pos(cur) = Len(Src)
       THEN /\ pc' = "down"                       \* caught up, clean exit
            /\ UNCHANGED <<vDx, dDx, vD, dD, cur>>
       ELSE /\ cur' = Src[Pos(cur) + 1]
            /\ pc' = "create"
            /\ UNCHANGED <<vDx, dDx, vD, dD>>
    /\ UNCHANGED <<vM, dM, vIx, dIx, vI, dI, vS, dS, role, recs, size, gc,
                   trunc, faults, purges, committed>>

FsyncData(next) ==
    /\ dD' = [dD EXCEPT ![cur] = vD[cur]]
    /\ pc' = next
    /\ UNCHANGED <<vDx, dDx, vD, vM, dM, vIx, dIx, vI, dI, vS, dS, role, recs,
                   cur, size, gc, trunc, faults, purges, committed>>

WFsync == pc = "w_fsync" /\ FsyncData("w_meta")

\* save_binlog_metadata(): atomic, durable put_object()
WMeta ==
    /\ pc = "w_meta"
    /\ vM' = [vM EXCEPT ![cur] = size + 1]
    /\ DirSync(vDx, vM', vIx, vI, vS)
    /\ size' = size + 1
    /\ committed' = <<Pos(cur), size + 1>>
    /\ pc' = "write"
    /\ UNCHANGED <<vDx, vD, dD, vIx, vI, vS, role, recs, cur, gc, trunc,
                   faults, purges>>

\* open_stream(create): truncating open; S3 creates nothing until a write
Create ==
    /\ pc = "create"
    /\ IF FS
       THEN /\ vDx' = vDx \cup {cur}
            /\ vD' = [vD EXCEPT ![cur] = <<>>]
            /\ dD' = IF cur \in vDx THEN dD ELSE [dD EXCEPT ![cur] = <<>>]
       ELSE /\ vD' = [vD EXCEPT ![cur] = <<>>]
            /\ UNCHANGED <<vDx, dD>>
    /\ size' = 0
    /\ pc' = "c_magic"
    /\ UNCHANGED <<dDx, vM, dM, vIx, dIx, vI, dI, vS, dS, role, recs, cur, gc,
                   trunc, faults, purges, committed>>

CMagic ==
    /\ pc = "c_magic"
    /\ AppendUnit(cur, 1)
    /\ pc' = IF FS THEN "c_fsync" ELSE "c_meta"
    /\ UNCHANGED <<vM, dM, vIx, dIx, vI, dI, vS, dS, role, recs, cur, size,
                   gc, trunc, faults, purges, committed>>

CFsync == pc = "c_fsync" /\ FsyncData("c_meta")

CMeta ==
    /\ pc = "c_meta"
    /\ vM' = [vM EXCEPT ![cur] = MAGIC]
    /\ DirSync(vDx, vM', vIx, vI, vS)
    /\ size' = MAGIC
    /\ pc' = "c_index"
    /\ UNCHANGED <<vDx, vD, dD, vIx, vI, vS, role, recs, cur, gc, trunc,
                   faults, purges, committed>>

CIndex ==
    /\ pc = "c_index"
    /\ recs' = Append(recs, cur)
    /\ vI' = recs' /\ vIx' = TRUE
    /\ DirSync(vDx, vM, TRUE, recs', vS)
    /\ committed' = <<Pos(cur), MAGIC>>
    /\ pc' = "write"
    /\ UNCHANGED <<vDx, vD, dD, vM, vS, role, cur, size, gc, trunc, faults,
                   purges>>

-----------------------------------------------------------------------------
(* purge_binlogs: commit the new index, then remove the victims.           *)

PChoose ==
    /\ pc = "p_choose"
    /\ IF Len(recs) < 2
       THEN pc' = "down" /\ UNCHANGED <<recs, vI, vIx, dDx, dM, dIx, dI, dS, gc>>
       ELSE \E i \in 1..(Len(recs) - 1) :
              LET victims == {recs[j] : j \in 1..i} IN
              /\ recs' = SubSeq(recs, i + 1, Len(recs))
              /\ vI' = recs' /\ vIx' = TRUE
              /\ DirSync(vDx, vM, TRUE, recs', vS)
              /\ gc' = DGc(victims) \cup MGc(victims)
              /\ pc' = "p_remove"
    /\ UNCHANGED <<vDx, vD, dD, vM, vS, role, cur, size, trunc, faults,
                   purges, committed>>

-----------------------------------------------------------------------------
(* Faults.                                                                 *)

Kill ==
    /\ pc \notin {"down", "failed", "assert"}
    /\ faults < MaxFaults
    /\ faults' = faults + 1
    /\ pc' = "down"
    /\ UNCHANGED <<vDx, dDx, vD, dD, vM, dM, vIx, dIx, vI, dI, vS, dS, role,
                   recs, cur, size, gc, trunc, purges, committed>>

\* length of the common prefix of two sequences
CPL(a, b) == CHOOSE k \in 0..Min(Len(a), Len(b)) :
               /\ SubSeq(a, 1, k) = SubSeq(b, 1, k)
               /\ (k = Min(Len(a), Len(b)) \/ a[k + 1] # b[k + 1])

\* power loss: every unsynced change may or may not have reached the disk,
\* independently per object; written-back file data is a prefix of the
\* page cache contents
PowerLoss ==
    /\ FS
    /\ pc \notin {"failed", "assert"}
    /\ faults < MaxFaults
    /\ faults' = faults + 1
    /\ \E xs \in SUBSET (vDx \cup dDx),
          c  \in [Seqs -> 0..(FULL + 1)],
          mm \in [Seqs -> BOOLEAN],
          bi \in BOOLEAN, bs \in BOOLEAN :
         /\ (vDx \cap dDx) \subseteq xs
         /\ \A n \in Seqs : c[n] = 0
                \/ (c[n] - 1 >= CPL(dD[n], vD[n]) /\ c[n] - 1 <= Len(vD[n]))
         /\ LET newD == [n \in Seqs |->
                           IF n \notin xs THEN <<>>
                           ELSE IF c[n] = 0 THEN dD[n]
                           ELSE SubSeq(vD[n], 1, c[n] - 1)]
                newM == [n \in Seqs |-> IF mm[n] THEN vM[n] ELSE dM[n]]
            IN /\ vDx' = xs /\ dDx' = xs
               /\ vD' = newD /\ dD' = newD
               /\ vM' = newM /\ dM' = newM
               /\ vIx' = (IF bi THEN vIx ELSE dIx) /\ dIx' = vIx'
               /\ vI' = (IF bi THEN vI ELSE dI) /\ dI' = vI'
               /\ vS' = (IF bs THEN vS ELSE dS) /\ dS' = vS'
    /\ pc' = "down"
    /\ UNCHANGED <<role, recs, cur, size, gc, trunc, purges, committed>>

Next ==
    \/ Start("fetch") \/ Start("purge")
    \/ InitS \/ RecTrunc \/ RecGc \/ RecSync
    \/ Open \/ Write \/ WFsync \/ WMeta
    \/ Create \/ CMagic \/ CFsync \/ CMeta \/ CIndex
    \/ PChoose
    \/ Kill \/ PowerLoss

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Properties.                                                             *)

\* every crash leaves a storage that the next start can repair
Recoverable == pc \notin {"failed", "assert"}

\* nothing is ever stored at the wrong offset
ContentOk == \A n \in vDx : \A i \in 1..Len(vD[n]) : vD[n][i] = i

\* resuming never goes back behind a durable metadata / index update
LexLE(a, b) == a[1] < b[1] \/ (a[1] = b[1] /\ a[2] <= b[2])
NoLoss == pc = "write" => LexLE(committed, <<Pos(cur), size>>)

\* the index names a contiguous run of the source's binlogs
IndexContiguous ==
    vIx => \E a \in 1..Len(Src) :
             /\ a + Len(vI) - 1 <= Len(Src)
             /\ \A i \in 1..Len(vI) : vI[i] = Src[a + i - 1]

=============================================================================
