# cython: language_level=3
"""Pack one sustained gear request for the GIL-free encounter search."""
from libc.stdint cimport int64_t, uint32_t, uint64_t
from libcpp.vector cimport vector
from ._encounter cimport PackedEncounter, freeze_scene_abi
include "_spell_common.pxi"
include "spellbook.pxi"

cdef extern from "spell_kernel.hpp" namespace "dfo_spell":
    cdef cppclass Token:
        void cancel() noexcept
        cpp_bool is_cancelled() noexcept
        cpp_bool has_incumbent() noexcept

cdef extern from "gear_search.hpp" namespace "dfo_gear":
    cdef cppclass Option:
        int mods[8]
        cpp_bool owned
    cdef cppclass Place:
        int item
        uint32_t mask
    cdef cppclass Slot:
        int id, lock, current, preferred
        vector[Place] entries

cdef extern from "gear_melee_search.hpp" namespace "dfo_gear_melee":
    cdef cppclass Item:
        Option spell
        uint64_t gold
        void set_armor(int, const vector[int]&) except +
    cdef cppclass Point:
        int slot(int) except +
        int policy
        int64_t damage, sp, hp, gold
        int alive
        const vector[vector[int64_t]]& witnesses() noexcept
    cdef cppclass Config:
        vector[Item] items
        vector[Slot] slots
        vector[Bundle] spells
        vector[vector[int]] policies
        vector[uint32_t] seeds
        vector[int] axes
        uint64_t gold, max_nodes, memory_bytes
        uint32_t empty
        double wall_seconds
    cdef cppclass Report:
        vector[vector[Point]] groups
        uint64_t nodes, pruned, layouts, trials, evaluations, work_bytes
        int end
        double first_seconds
    Report search(const Config&, const PackedEncounter&, Token&) except + nogil

cdef class CancelToken:
    cdef Token token

    def cancel(self):
        self.token.cancel()

    def cancelled(self):
        return self.token.is_cancelled()

    def has_incumbent(self):
        return self.token.has_incumbent()


def _integer(v, lo, hi):
    if type(v) is not int or not lo <= v <= hi:
        raise ValueError("Invalid packed melee search integer")
    return v


def traverse(scene, items, slots, bundles, policies, seeds, axes, *, budget,
             empty, max_nodes, memory_bytes, wall_seconds, CancelToken cancel=None):
    cdef Config cfg
    cdef PackedEncounter packed=freeze_scene_abi(scene)
    cdef Item item
    cdef Slot slot
    cdef Place p
    cdef Point row
    cdef Report out
    cdef CancelToken token = CancelToken() if cancel is None else cancel
    cfg.seeds = seeds
    cfg.axes = axes
    cfg.gold = budget
    cfg.empty = empty
    cfg.max_nodes = max_nodes
    cfg.memory_bytes = memory_bytes
    cfg.wall_seconds = wall_seconds
    if len(slots) != 27 or not cfg.seeds.size():
        raise ValueError("Invalid packed melee search dimensions")
    for mods, owned, gold, section, armor in items:
        if len(mods) != 8 or len(armor) != 12:
            raise ValueError("Invalid packed melee item")
        for i, v in enumerate(mods):
            item.spell.mods[i] = _integer(v,0,1000)
        item.spell.owned = owned
        item.gold = _integer(gold,0,2**53-1)
        item.set_armor(_integer(section,-1,7),armor)
        cfg.items.push_back(item)
    for i, (lock,current,preferred,places) in enumerate(slots):
        slot.id = i
        slot.lock = _integer(lock,-2,len(items))
        slot.current = _integer(current,-1,len(items))
        slot.preferred = _integer(preferred,-1,26)
        slot.entries.clear()
        for index,mask in places:
            p.item = _integer(index,0,len(items)-1)
            p.mask = _integer(mask,1,(1<<27)-1)
            slot.entries.push_back(p)
        cfg.slots.push_back(slot)
    for bundle in bundles:
        cfg.spells.push_back(prepare_bundle(bundle))
    cfg.policies = [[_integer(i,0,len(bundles)-1) for i in policy] for policy in policies]
    with nogil:
        out = search(cfg,packed,token.token)
    groups = []
    for group in out.groups:
        rows = []
        for row in group:
            rows.append({"slots":tuple(row.slot(i) for i in range(27)), "policy":row.policy,
                         "components":(row.damage,row.sp,row.hp,row.alive,row.gold),
                         "trials":row.witnesses()})
        groups.append(rows)
    return {"groups":groups, "termination":("exhausted","node_limit","time_limit","memory_limit","cancelled")[out.end],
            "nodes":out.nodes,"pruned":out.pruned,"layouts":out.layouts,"trials_completed":out.trials,
            "evaluations":out.evaluations,"work_bytes":out.work_bytes,
            "first_feasible_seconds":out.first_seconds if out.first_seconds >= 0 else None}
