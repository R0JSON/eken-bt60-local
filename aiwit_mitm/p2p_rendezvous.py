import socket,json,struct,time
PORT=37051
KEY=b'jq_Q#`@Ui{&Nx:1HVMrvw$zKT[GX<9Wg'
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(('0.0.0.0',PORT))
clients={}
def xor(b): return bytes(x^KEY[i%len(KEY)] for i,x in enumerate(b))
def send(addr,obj,enc):
    body=json.dumps(obj,separators=(',',':')).encode()
    cmd=0x78 if enc else 0x62
    if enc: body=xor(body)
    hdr=bytes([0x80,cmd,0,0])+struct.pack('<I',int(time.time()))+struct.pack('<I',12+len(body))
    s.sendto(hdr+body,addr)
def log(*a): print(time.strftime('%H:%M:%S'),*a,flush=True)
while True:
    data,addr=s.recvfrom(65535)
    if len(data)<13: continue
    body=data[12:]; enc=body[:1]!=b'{'
    if enc: body=xor(body)
    try: msg=json.loads(body)
    except Exception as e: continue
    cmd=msg.get('cmd'); udid=msg.get('udid'); peer=msg.get('peer')
    if udid: clients[udid]=(addr,msg,enc)
    log('RX',addr,'enc',enc,'cmd',cmd,'udid',udid,'peer',peer)
    # route between app and camera
    if cmd in ('connect','ready','sync','ack','can-send','can-recv','can-schedule','state','heartbeat','login','disconnect','bye'):
        target=peer
        if not target:
            # heartbeat/login with no peer: ignore routing
            continue
        t=clients.get(target)
        if not t: 
            log('  wait target',target); continue
        taddr,tmsg,tenc=t
        out=dict(msg)
        # make sure both sides know the other's address
        out.setdefault('ip',addr[0]); out.setdefault('port',addr[1])
        out['peer']=target; out['udid']=udid or msg.get('udid','')
        if cmd=='connect':
            # login response with peer's address
            send(addr,{'cmd':'login','rflag':1,'udid':target,'ip':taddr[0],'port':taddr[1],'peer':target,'err_no':0},enc)
            send(taddr,{'cmd':'login','rflag':1,'udid':udid,'ip':addr[0],'port':addr[1],'peer':udid,'err_no':0},tenc)
            log('  PAIR',udid,addr,'<->',target,taddr)
        send(taddr,out,tenc)
        log('  FWD',cmd,'to',target,taddr)
