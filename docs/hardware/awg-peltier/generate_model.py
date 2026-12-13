import math
L=[]; A=L.append
def R(k,x,y):  # rotate point by k*90deg about z
    for _ in range(k): x,y=-y,x
    return round(x,2),round(y,2)
def S(k,sx,sy): return (sy,sx) if k%2 else (sx,sy)
def boxes(k,items):  # items: (cx,cy,cz,sx,sy,sz) in +x frame
    out=[]
    for cx,cy,cz,sx,sy,sz in items:
        x,y=R(k,cx,cy); a,b=S(k,sx,sy); out.append(f"box({a},{b},{sz},at=({x},{y},{cz}))")
    return out
def union(name,parts,matl):
    A(f"{name} = {parts[0]}" + "".join(f" | add({p})" for p in parts[1:]) + f" | {matl}")
A('units("mm")')
# ---- clay pot (glazed inside), water tap
A('pot = revolve([(0,0),(140,0),(200,80),(230,200),(210,320),(150,400),(170,420),(0,420)],segs=96) | shell(12, open_top=true) | mat("terracotta", color=(0.72,0.36,0.22), roughness=0.9)')
A('tap = cyl(9,50,axis=x,segs=24,at=(196,0,50)) | add(cyl(6,32,segs=24,at=(213,0,36))) | add(cyl(14,11,axis=x,segs=24,at=(183,0,50))) | mat("brass", color=(0.78,0.6,0.25), metallic=1, roughness=0.3)')
# ---- condenser tray, funnel, drain
A('tray = cyl(245,10,z0=428,segs=96) | cut(cyl(11,30,at=(0,0,433))) | mat("tray", color=(0.85,0.85,0.88), metallic=0.8, roughness=0.35)')
A('funnel = revolve([(11,440),(14,440),(92,496),(92,500),(88,500),(10,444)],segs=64) | mat("stainless", color=(0.8,0.82,0.85), metallic=1, roughness=0.25)')
A('drain = pipe(10,7,70,z0=372) | mat("stainless")')
A('mesh_filter = cyl(30,3,z0=470) | mat("filter", color=(0.2,0.2,0.2), roughness=0.8)')
# ---- cold core: 150x150x220 Al square tube with 15 vertical fins (drip-friendly)
fins="".join(f" | add(box(1.6,138,214,at=({-63+9*i},0,610)))" for i in range(15))
A('cold_core = box(150,150,220,z0=500) | cut(box(138,138,240), at=(0,0,610))'+fins+' | mat("cold_al", color=(0.55,0.72,0.92), metallic=0.9, roughness=0.3)')
# ---- 48 TEC modules: 12 per face (3 cols x 4 rows), 40x40x4
tec=[]
for k in range(4):
    tec+=boxes(k,[(77,y,z,4,40,40) for y in (-50,0,50) for z in (535,585,635,685)])
union("peltiers",tec,'mat("ceramic", color=(0.95,0.95,0.93), roughness=0.6)')
# ---- foam gasket frames around TECs (thermal break between hot & cold)
gk=[]
for k in range(4):
    gk+=boxes(k,[(77,0,505,4,160,10),(77,0,715,4,160,10),(77,-77,610,4,6,220),(77,77,610,4,6,220)])
union("foam_gasket",gk,'mat("foam", color=(0.12,0.12,0.14), roughness=1)')
# ---- 4 hot-side heat sinks: 8mm base + 29 fins x 70mm
for k in range(4):
    it=[(83,0,610,8,170,230)]+[(122,-84+6*j,610,70,1.5,230) for j in range(29)]
    union(f"hot_sink_{k}",boxes(k,it),'mat("hot_al", color=(0.75,0.75,0.78), metallic=0.9, roughness=0.4)')
# ---- 8 x 120mm hot-side fans (2 per face), axis normal to face
for k in range(4):
    ax="x" if k%2==0 else "y"
    for n,z in enumerate((550,670)):
        x,y=R(k,170,0); a,b=S(k,25,120)
        parts=[f"box({a},{b},120,at=({x},{y},{z})) | cut(cyl(58,40,axis={ax},segs=48), at=({x},{y},{z}))",
               f"cyl(20,25,axis={ax},at=({x},{y},{z}))"]
        for i in range(7):
            ang=i*360/7; r=38
            yy=r*math.cos(math.radians(ang)); zz=r*math.sin(math.radians(ang))
            bx,by=R(k,170,yy); a2,b2=S(k,4,34)
            rot=f"({ang+90},0,0)" if k%2==0 else f"(0,{ang+90},0)"
            parts.append(f"box({a2},{b2},20,at=({bx},{by},{z+zz:.1f}),rot={rot})")
        A(f"fan_{k}_{n} = "+parts[0]+"".join(f" | add({p})" for p in parts[1:])+' | mat("fan", color=(0.08,0.08,0.09), roughness=0.5)')
# ---- top intake: shroud + 140mm fan blowing humid air DOWN through cold core
A('shroud = pipe(76,72,22,z0=720) | mat("fan")')
tp=["box(140,140,25,at=(0,0,754)) | cut(cyl(68,40,segs=48), at=(0,0,754))","cyl(22,25,at=(0,0,754))"]
for i in range(9):
    ang=i*40; x=44*math.cos(math.radians(ang)); y=44*math.sin(math.radians(ang))
    tp.append(f"box(40,4,22,at=({x:.1f},{y:.1f},754),rot=(0,0,{ang}))")
A("intake_fan = "+" | add(".join([tp[0]]+[p+")" for p in tp[1:]]).replace(" | add(","| add(",1)+' | mat("fan")')
# ---- housing (translucent so internals are visible): side windows for hot fans, bottom louvers
cuts=[]
for k in range(4):
    x,y=R(k,240,0); a,b=S(k,30,135); cuts.append(f"cut(box({a},{b},255), at=({x},{y},610))")
A('housing = pipe(242,236,330,z0=438,segs=96) | '+" | ".join(cuts)+' | mat("polycarb", color=(0.75,0.85,0.95,0.18), alpha=0.18, roughness=0.1, double_sided=true)')
A('top_cap = cyl(242,8,z0=768,segs=96) | cut(cyl(70,30,segs=64), at=(0,0,772))'+"".join(f" | cut(cyl(6,30,segs=12), at=({r*math.cos(math.radians(t)):.1f},{r*math.sin(math.radians(t)):.1f},772))" for r in (120,150,180,210) for t in range(0,360,15))+' | mat("cap", color=(0.92,0.92,0.9), roughness=0.5)')
A('intake_grille = '+"cyl(70,2,z0=776,segs=64) | cut(cyl(66,6,segs=64), at=(0,0,777))"+"".join(f" | add(box(134,2.5,2,at=(0,{d},777)))" for d in range(-60,61,15))+' | mat("fan")')
# ---- controller / PSU box (24 V, 2 TECs in series per string) on the housing
A('controller = box(18,110,70,at=(171,171,700),rot=(0,0,45)) | mat("ctrl", color=(0.15,0.17,0.2), roughness=0.4)')
A('display = box(2,60,30,at=(178,178,710),rot=(0,0,45)) | mat("screen", color=(0.1,0.5,0.9), emissive=(0.1,0.5,0.9))')
open("awg.sp","w").write("\n".join(L)+"\n")
print(len(L),"lines")
