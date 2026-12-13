import math
P=101.325
def psat(T): return 0.61094*math.exp(17.625*T/(T+243.04))  # kPa
def w(T,RH): pv=RH*psat(T); return 0.622*pv/(P-pv)
def h(T,w): return 1.006*T + w*(2501+1.86*T)
def dew(T,RH):
    a=math.log(RH*psat(T)/0.61094); return 243.04*a/(17.625-a)
TARGET=15.0/86400  # kg/s
# TEC1-12706-class module params (127 couples), hot side ref
S,R,K=0.053,1.98,0.51
def tec(I,Tc,Th):
    dT=Th-Tc; Tck=Tc+273.15
    Qc=S*I*Tck-0.5*I*I*R-K*dT
    Pin=S*I*dT+I*I*R
    return Qc,Pin
for T,RH,lab in [(30,0.70,"humid 30C/70%"),(30,0.60,"design 30C/60%"),(25,0.50,"mild 25C/50%"),(35,0.40,"dry 35C/40%")]:
    w1=w(T,RH); td=dew(T,RH)
    Tcoil=8.0   # cold fin surface
    BF=0.35     # coil bypass factor (fraction of air not reaching coil)
    Tout=BF*T+(1-BF)*(Tcoil+2)
    wout=min(w1,BF*w1+(1-BF)*w(Tcoil+2,1.0))
    dw=w1-wout
    if dw<=0: print(lab,"no condensation"); continue
    m=TARGET/dw; V=m/1.18*3600
    Qcool=1000*m*(h(T,w1)-h(Tout,wout))
    # TEC: cold junction ~ 3C (5K below fin), hot junction = ambient+12K (sink rise)
    Tc,Th=Tcoil-5,T+12
    best=None
    for I in [x/10 for x in range(10,61)]:
        Qc,Pin=tec(I,Tc,Th)
        if Qc<=0: continue
        n=math.ceil(Qcool/Qc); tot=n*Pin
        if best is None or tot<best[2]: best=(I,n,tot,Qc,Pin)
    I,n,tot,Qc,Pin=best
    nmax=math.ceil(Qcool/max(tec(i/10,Tc,Th)[0] for i in range(10,61)))
    kwh=(tot+60)*24/1000
    print(f"{lab}: dew {td:.1f}C, dw {dw*1000:.1f} g/kg, airflow {V:.0f} m3/h, Qcool {Qcool:.0f} W | "
          f"min-power: {n} TECs @ {I}A ({Qc:.1f}W cold, COP {Qc/Pin:.2f}) -> {tot:.0f} W elec, heat out {tot+Qcool:.0f} W, {kwh:.1f} kWh/day = {kwh/15:.2f} kWh/L | min-count {nmax} TECs")
