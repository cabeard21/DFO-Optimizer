#pragma once
#include "gear_search.hpp"
#include "encounter_kernel.hpp"
#include <memory>
#include <tuple>

namespace dfo_gear_melee {
using namespace dfo_gear;
struct Item {
    Option spell;
    int armor_slot=-1;
    dfo_enc::ArmorPiece armor;
    uint64_t gold=0;
    void set_armor(int slot,const std::vector<int>& row) {
        armor_slot=slot;
        if (slot < 0) return;
        armor.condition=row.at(0); armor.maximum=row.at(1);
        armor.type=row.at(2); armor.covers=row.at(3);
        std::copy_n(row.begin()+4,8,armor.rows.begin());
    }
};

struct Point {
    Slots slots{};
    int policy=0, alive=0, changes=0, pieces=0;
    int64_t hp=0, damage=0, sp=0, gold=0;
    std::shared_ptr<const std::vector<std::vector<int64_t>>> trials;
    int slot(int i) const { return slots.at(i); }
    const std::vector<std::vector<int64_t>>& witnesses() const { return *trials; }
};

struct Config {
    std::vector<Item> items;
    std::vector<Slot> slots;
    std::vector<dfo_book::Bundle> spells;
    std::vector<std::vector<int>> policies;
    std::vector<uint32_t> seeds;
    std::vector<int> axes;
    uint64_t gold=0, max_nodes=0, memory_bytes=0;
    uint32_t empty=0;
    double wall_seconds=0;
};

struct Report {
    std::vector<std::vector<Point>> groups;
    uint64_t nodes=0, pruned=0, layouts=0, trials=0, evaluations=0, work_bytes=0;
    int end=0;
    double first_seconds=-1;
};

inline int order(const Point& a,const Point& b,int i) {
    switch (i) {
        case 1:return dfo_enc::metric_order(a.alive,b.alive);
        case 2:return dfo_enc::metric_order(a.hp,b.hp);
        case 3:return dfo_enc::compare_ratio(a.damage,a.sp,b.damage,b.sp);
        case 4:return dfo_enc::metric_order(b.sp,a.sp);
        case 5:return dfo_enc::metric_order(b.gold,a.gold);
        default:return 0;
    }
}

inline bool wins(const Point& a,const Point& b,int axis) {
    const int metric=order(a,b,axis);
    if (a.damage < b.damage || metric < 0) return false;
    if (a.damage > b.damage || metric > 0) return true;
    return std::tie(a.changes,a.pieces,a.slots,a.policy) <= std::tie(b.changes,b.pieces,b.slots,b.policy);
}

class Search {
    const Config& cfg;
    const dfo_enc::Encounter& base;
    dfo_spell::Token& flag;
    Clock::time_point start=Clock::now();
    Report out;
    Slots selected{};
    std::vector<bool> used;
    uint64_t spent=0, fixed_bytes=0, archived=0;

    double elapsed() const { return std::chrono::duration<double>(Clock::now()-start).count(); }
    bool step() {
        if (flag.is_cancelled()) out.end=4;
        else if (cfg.max_nodes && out.nodes>=cfg.max_nodes) out.end=1;
        else if (cfg.wall_seconds && elapsed()>=cfg.wall_seconds) out.end=2;
        if (out.end) return false;
        ++out.nodes;
        return true;
    }
    uint64_t point_bytes() const { return 4*sizeof(Point)+256+cfg.seeds.size()*256; }
    bool fits(uint64_t extra=0) {
        const auto bytes=fixed_bytes+archived*point_bytes()+extra;
        if (bytes>cfg.memory_bytes) { out.end=3; return false; }
        out.work_bytes=std::max(out.work_bytes,bytes);
        return true;
    }
    void publish(const Point& p) {
        // Reserve for one witness per group before changing any archive.
        if (!fits(point_bytes()*out.groups.size())) return;
        for (size_t i=0;i<out.groups.size();++i) {
            const int axis=cfg.axes[i];
            if (axis==3 && !p.sp) continue;
            auto& group=out.groups[i];
            if (std::any_of(group.begin(),group.end(),[&](const Point& old){return wins(old,p,axis);}))
                continue;
            archived-=group.size();
            group.erase(std::remove_if(group.begin(),group.end(),[&](const Point& old){return wins(p,old,axis);}),
                        group.end());
            if (group.size() < group.capacity()/2) group.shrink_to_fit();
            group.push_back(p);
            archived+=group.size();
        }
        if (out.first_seconds<0) {out.first_seconds=elapsed();flag.incumbent.store(true);}
    }
    bool reachable(const Slot& s,int id) const {
        if (s.preferred<0 || selected[s.preferred]>=0 || id==s.current) return true;
        const auto& first=cfg.slots.at(s.preferred);
        if (first.current>=0 && first.current!=id) return true;
        for (auto p:first.entries) if (p.item!=id && cfg.items[p.item].spell.owned) return true;
        return false;
    }
    void evaluate_policy(const dfo_enc::Encounter& scene,const std::vector<dfo_enc::Spell>& spells,
                         int p,Point point) {
        if (!step() || !fits(point_bytes()*out.groups.size())) return;
        if (cfg.max_nodes && out.nodes>=cfg.max_nodes) {out.end=1;return;}
        dfo_enc::Limits limits;
        limits.mark_incumbent=false;
        limits.max_events=cfg.max_nodes ? cfg.max_nodes-out.nodes : 0;
        limits.wall_seconds=cfg.wall_seconds ? std::max(1e-12,cfg.wall_seconds-elapsed()) : 0;
        limits.memory_bytes=cfg.memory_bytes-fixed_bytes-archived*point_bytes();
        std::vector<dfo_enc::Rule> policy;
        for (int index:cfg.policies[p]) {dfo_enc::Rule rule;rule.spell=index;policy.push_back(rule);}
        const auto result=dfo_enc::evaluate(scene,spells,{policy},cfg.seeds,limits,flag);
        out.nodes+=result.events;
        out.trials+=result.trials_completed;
        out.work_bytes=std::max(out.work_bytes,result.work_bytes+fixed_bytes+archived*point_bytes());
        if (result.end) {out.end=result.end;return;}
        if (result.rows.size()!=1 || result.rows.front().trials.size()!=cfg.seeds.size())
            throw std::logic_error("incomplete melee trial panel");
        auto trials=std::make_shared<std::vector<std::vector<int64_t>>>();
        trials->reserve(cfg.seeds.size());
        for (const auto& t:result.rows.front().trials) {
            point.damage+=t.damage;
            point.sp+=t.spent_sp;
            point.hp+=t.dead ? 0 : t.end_hp;
            point.alive+=!t.dead;
            trials->push_back({t.damage,t.spent_sp,t.end_hp,t.end_sp,t.dead,t.cleared,t.casts,
                               t.incoming_swings,t.incoming_hits,t.end_us,static_cast<int64_t>(t.draws)});
        }
        point.policy=p;
        point.trials=std::move(trials);
        ++out.evaluations;
        publish(point);
    }
    void score() {
        auto scene=base;
        Point point;
        point.slots=selected;
        point.gold=spent;
        Mods mods{};
        for (const auto& s:cfg.slots) {
            const int id=selected[s.id];
            point.changes+=id!=s.current;
            if (id<0) continue;
            if (!reachable(s,id)) {++out.pruned;return;}
            ++point.pieces;
            const auto& item=cfg.items[id];
            fold(mods,item.spell,true);
            if (item.armor_slot>=0) scene.fighters.at(0).armor.at(item.armor_slot)=item.armor;
        }
        scene.caster=dfo_gear::apply(base.caster,mods);
        scene.fighters.at(0).stats[6]=scene.caster.speed;
        std::vector<dfo_enc::Spell> spells;
        for (const auto& spell:cfg.spells) spells.push_back(dfo_enc::from_bundle(scene.caster,spell));
        ++out.layouts;
        for (size_t p=0;p<cfg.policies.size() && !out.end;++p)
            evaluate_policy(scene,spells,static_cast<int>(p),point);
    }
    void visit(int index,uint32_t occupied) {
        if (!step()) return;
        while (index<27 && cfg.slots[index].entries.empty() && cfg.slots[index].lock<0) ++index;
        if (index==27) { score(); return; }
        const auto& slot=cfg.slots[index];
        if (slot.lock!=-1) for (auto p:slot.entries) {
            if (slot.lock>=0 && p.item!=slot.lock) continue;
            const auto& item=cfg.items.at(p.item);
            if (used[p.item] || ((occupied|cfg.empty)&p.mask) || item.gold>cfg.gold-spent) {
                ++out.pruned;
                continue;
            }
            used[p.item]=true;selected[index]=p.item;spent+=item.gold;
            visit(index+1,occupied|p.mask);
            used[p.item]=false;selected[index]=-1;spent-=item.gold;
            if (out.end) return;
        }
        if (slot.lock<0) visit(index+1,occupied);
    }
public:
    Search(const Config& config,const dfo_enc::Encounter& scene,dfo_spell::Token& token)
        :cfg(config),base(scene),flag(token),used(cfg.items.size()) {
        selected.fill(-1);
        out.groups.resize(cfg.axes.size());
    }
    Report run() {
        fixed_bytes=4096+cfg.items.size()*sizeof(Item)+cfg.slots.size()*sizeof(Slot)
            +base.incoming.size()*sizeof(dfo_enc::Incoming)+cfg.spells.size()*1024;
        for (auto& s:cfg.slots) fixed_bytes+=s.entries.size()*sizeof(Place);
        for (auto& p:cfg.policies) fixed_bytes+=128+p.size()*sizeof(int);
        if (fits()) visit(0,0);
        return std::move(out);
    }
};

inline Report search(const Config& cfg,const dfo_enc::Encounter& scene,dfo_spell::Token& flag) {
    return Search(cfg,scene,flag).run();
}
}
