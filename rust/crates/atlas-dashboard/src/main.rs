mod native; mod operator; mod phase2; mod phase3; mod phase4; mod phase5; mod phase6; mod room_dispatch;
use axum::{body::Body, extract::{ws::{Message, WebSocket, WebSocketUpgrade}, ConnectInfo, Path, State}, http::{header, HeaderMap, Method, Request, StatusCode, Uri}, middleware::{self, Next}, response::{IntoResponse, Response}, routing::{delete, get, post}, Json, Router};
use argon2::{password_hash::{PasswordHash, PasswordVerifier}, Argon2};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use rand::{rngs::OsRng, RngCore};
use rusqlite::{params, Connection, OptionalExtension};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::{collections::HashMap, net::SocketAddr, path::{Path as FsPath, PathBuf}, sync::{Arc, Mutex}, time::{SystemTime, UNIX_EPOCH}};
#[derive(Clone)] pub(crate) struct Cfg{pub(crate) port:u16,pub(crate) data:PathBuf,pub(crate) db:PathBuf,pub(crate) dist:PathBuf,pub(crate) hosts:Vec<String>,pub(crate) tls:bool,pub(crate) root:PathBuf}
#[derive(Clone)] pub(crate) struct App{pub(crate) cfg:Cfg,pub(crate) rates:Arc<Mutex<HashMap<String,(i64,i64)>>>}
pub(crate) fn now()->i64{SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs() as i64}
pub(crate) fn envs(k:&str,d:&str)->String{std::env::var(k).unwrap_or_else(|_|d.into())}
pub(crate) fn envi(k:&str,d:i64)->i64{std::env::var(k).ok().and_then(|v|v.parse().ok()).unwrap_or(d)}
pub(crate) fn envb(k:&str)->bool{matches!(envs(k,"0").to_lowercase().as_str(),"1"|"true"|"yes"|"on")}
pub(crate) fn cfg()->Cfg{let root=std::env::current_dir().unwrap();let data=std::env::var("DASHBOARD_DATA_DIR").map(PathBuf::from).unwrap_or_else(|_|std::env::var("ATLAS_DATA_DIR").map(|v|PathBuf::from(v).join("dashboard")).unwrap_or_else(|_|root.join("data/dashboard")));let db=std::env::var("DASHBOARD_DB").map(PathBuf::from).unwrap_or_else(|_|data.join("atlas.db"));let dist=std::env::var("DASHBOARD_WEB_DIST").map(PathBuf::from).unwrap_or_else(|_|root.join("dashboard/web/dist"));let hosts=envs("DASHBOARD_ALLOWED_HOSTS","").split(',').map(|s|s.trim().to_lowercase()).filter(|s|!s.is_empty()).collect::<Vec<_>>();Cfg{port:envi("DASHBOARD_PORT",8080) as u16,data,db,dist,hosts:if hosts.is_empty(){vec!["localhost".into(),"127.0.0.1".into(),"::1".into()]}else{hosts},tls:envb("DASHBOARD_PUBLIC_TLS"),root}}
pub(crate) fn conn(c:&Cfg)->Connection{let _=std::fs::create_dir_all(&c.data);let x=Connection::open(&c.db).unwrap();x.busy_timeout(std::time::Duration::from_secs(10)).unwrap();let _=x.execute_batch("PRAGMA journal_mode=WAL;PRAGMA foreign_keys=ON;");x}
pub(crate) fn init(c:&Cfg){let x=conn(c);x.execute_batch(r#"
CREATE TABLE IF NOT EXISTS admin(id INTEGER PRIMARY KEY CHECK(id=1),username TEXT NOT NULL,password_hash TEXT NOT NULL,owner_key TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL,password_changed_at INTEGER NOT NULL,email TEXT);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,created_at INTEGER NOT NULL,last_seen INTEGER NOT NULL,expires_at INTEGER NOT NULL,ip TEXT,user_agent TEXT,revoked INTEGER NOT NULL DEFAULT 0,reauth_at INTEGER NOT NULL DEFAULT 0,csrf_token TEXT);
CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY AUTOINCREMENT,ts INTEGER NOT NULL,event TEXT NOT NULL,actor TEXT,ip TEXT,detail TEXT,hmac TEXT);
CREATE TABLE IF NOT EXISTS login_attempt(id INTEGER PRIMARY KEY AUTOINCREMENT,ts INTEGER NOT NULL,ip TEXT,username TEXT,ok INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS metric_samples(id INTEGER PRIMARY KEY AUTOINCREMENT,ts INTEGER NOT NULL,active_reqs INTEGER,total_keys INTEGER,healthy_keys INTEGER,avg_latency_ms REAL,error_rate REAL,throughput REAL);
CREATE TABLE IF NOT EXISTS password_history(id INTEGER PRIMARY KEY AUTOINCREMENT,password_hash TEXT NOT NULL,created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS rate_limit(key TEXT NOT NULL,window_start INTEGER NOT NULL,count INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(key,window_start));
CREATE INDEX IF NOT EXISTS idx_login_attempt_ip_ts ON login_attempt(ip,ts);
CREATE TABLE IF NOT EXISTS chat_session(id TEXT PRIMARY KEY,agent TEXT NOT NULL,title TEXT NOT NULL DEFAULT '',model TEXT NOT NULL DEFAULT '',cwd TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT 'idle',agent_ref TEXT NOT NULL DEFAULT '',turn_id TEXT NOT NULL DEFAULT '',permission_mode TEXT NOT NULL DEFAULT '',effort TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,owner TEXT NOT NULL DEFAULT '',folder TEXT NOT NULL DEFAULT '',archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS chat_message(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,role TEXT NOT NULL,content TEXT NOT NULL,ts INTEGER NOT NULL,turn_id TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS chat_event(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,turn_id TEXT NOT NULL DEFAULT '',kind TEXT NOT NULL,name TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT '',text TEXT NOT NULL DEFAULT '',meta TEXT NOT NULL DEFAULT '',seq INTEGER NOT NULL,ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS chat_notification(id TEXT PRIMARY KEY,kind TEXT NOT NULL,agent TEXT NOT NULL DEFAULT '',session_id TEXT NOT NULL DEFAULT '',title TEXT NOT NULL DEFAULT '',body TEXT NOT NULL DEFAULT '',ts INTEGER NOT NULL,read INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS chat_setting(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_recent_folder(owner TEXT NOT NULL,path TEXT NOT NULL,ts INTEGER NOT NULL,PRIMARY KEY(owner,path));
CREATE TABLE IF NOT EXISTS chat_approval_rule(id TEXT PRIMARY KEY,agent TEXT NOT NULL DEFAULT '',tool TEXT NOT NULL DEFAULT '',action TEXT NOT NULL DEFAULT '',folder TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL DEFAULT 0,expires_at INTEGER NOT NULL DEFAULT 0);

"#).unwrap();phase3::ensure_schema(c);}
pub(crate) fn err(code:u16,detail:&str)->Response{let title=match code{400=>"Bad Request",401=>"Unauthorized",403=>"Forbidden",404=>"Not Found",405=>"Method Not Allowed",409=>"Conflict",410=>"Gone",413=>"Payload Too Large",415=>"Unsupported Media Type",429=>"Too Many Requests",500=>"Internal Server Error",_=>"Error"};let d=if detail.is_empty(){match code{400=>"The request could not be understood.",401=>"Authentication is required to access this resource.",403=>"You do not have permission to access this resource.",404=>"The requested resource could not be found.",405=>"This method is not allowed for the requested resource.",409=>"The request conflicts with the current state.",410=>"This resource is no longer available.",413=>"The request body exceeds the allowed limit.",415=>"Mutating API requests must use application/json.",429=>"Rate limit exceeded. Please try again later.",500=>"An unexpected error occurred. Please try again.",502=>"The upstream service is unavailable.",_=>"An error occurred."}}else{detail};(StatusCode::from_u16(code).unwrap(),Json(json!({"error":{"code":code,"title":title,"detail":d}}))).into_response()}
pub(crate) fn canonical(v:&Value)->Vec<u8>{serde_json::to_vec(v).unwrap()}
pub(crate) fn cached(h:&HeaderMap,v:Value,max_age:i64,extra:Vec<(String,String)>)->Response{let body=canonical(&v);let etag=format!("\"{}\"",&hex(&Sha256::digest(&body))[..32]);let cc=if max_age>0{format!("private, max-age={}",max_age)}else{"private, max-age=0, must-revalidate".into()};let inm=h.get("if-none-match").and_then(|x|x.to_str().ok()).unwrap_or("");let matched=inm.split(',').any(|c|c.trim()=="*"||c.trim().trim_start_matches("W/").trim()==etag);let mut r=if matched{let mut x=Response::new(Body::empty());*x.status_mut()=StatusCode::NOT_MODIFIED;x}else{Response::new(Body::from(body))};let hh=r.headers_mut();hh.insert(header::ETAG,etag.parse().unwrap());hh.insert(header::CACHE_CONTROL,cc.parse().unwrap());hh.insert(header::VARY,"Cookie".parse().unwrap());hh.insert(header::CONTENT_TYPE,"application/json".parse().unwrap());for(k,v)in extra{hh.insert(k.parse::<header::HeaderName>().unwrap(),v.parse().unwrap());}r}
pub(crate) fn hex(b:&[u8])->String{b.iter().map(|x|format!("{:02x}",x)).collect()}
pub(crate) fn token()->String{let mut b=[0u8;32];OsRng.fill_bytes(&mut b);URL_SAFE_NO_PAD.encode(b)}
pub(crate) fn hash_token(s:&str)->String{hex(&Sha256::digest(s.as_bytes()))}
pub(crate) fn cookies(h:&HeaderMap)->HashMap<String,String>{h.get(header::COOKIE).and_then(|v|v.to_str().ok()).unwrap_or("").split(';').filter_map(|p|p.trim().split_once('=')).map(|(k,v)|(k.into(),v.into())).collect()}
pub(crate) fn peer(a:ConnectInfo<SocketAddr>)->String{a.0.ip().to_string()}
pub(crate) fn client_ip(h:&HeaderMap,p:&str)->String{let loopback=p=="127.0.0.1"||p=="::1";if loopback{if let Some(v)=h.get("x-atlas-client-ip").and_then(|x|x.to_str().ok()){if h.get("x-forwarded-for").is_none()&&h.get("x-real-ip").is_none(){return v.into();}}if let Some(v)=h.get("x-forwarded-for").and_then(|x|x.to_str().ok()){if let Some(x)=v.rsplit(',').next(){return x.trim().into();}}if let Some(v)=h.get("x-real-ip").and_then(|x|x.to_str().ok()){return v.into();}}p.into()}
#[derive(Clone)] pub(crate) struct Sess{pub(crate) created:i64,pub(crate) expires:i64,pub(crate) ip:String,pub(crate) csrf:String}
pub(crate) fn valid_session(c:&Cfg,sid:&str,ip:&str)->Option<Sess>{if sid.is_empty(){return None;}let x=conn(c);let row=x.query_row("SELECT created_at,last_seen,expires_at,ip,csrf_token FROM sessions WHERE id=? AND revoked=0",params![hash_token(sid)],|r|Ok((r.get::<_,i64>(0)?,r.get::<_,i64>(1)?,r.get::<_,i64>(2)?,r.get::<_,Option<String>>(3)?.unwrap_or_default(),r.get::<_,Option<String>>(4)?.unwrap_or_default()))).optional().ok()??;let ts=now();if row.2<ts||ts-row.1>envi("DASHBOARD_SESSION_IDLE",1800){let _=x.execute("UPDATE sessions SET revoked=1 WHERE id=?",params![hash_token(sid)]);return None;}if !row.3.is_empty()&&row.3!=ip{return None;}if ts-row.1>=60{let _=x.execute("UPDATE sessions SET last_seen=? WHERE id=? AND revoked=0 AND last_seen<=?",params![ts,hash_token(sid),ts-60]);}Some(Sess{created:row.0,expires:row.2,ip:row.3,csrf:row.4})}
pub(crate) fn require(app:&App,h:&HeaderMap,ip:&str)->Result<Sess,Response>{let sid=cookies(h).get("atlas_session").cloned().unwrap_or_default();valid_session(&app.cfg,&sid,ip).ok_or_else(||err(401,"Authentication required"))}
pub(crate) fn require_csrf(app:&App,h:&HeaderMap)->Result<(),Response>{let ck=cookies(h);let cookie=ck.get("atlas_csrf").cloned().unwrap_or_default();let head=h.get("x-csrf-token").and_then(|v|v.to_str().ok()).unwrap_or("");let sid=ck.get("atlas_session").cloned().unwrap_or_default();let x=conn(&app.cfg);let stored:String=x.query_row("SELECT csrf_token FROM sessions WHERE id=? AND revoked=0",params![hash_token(&sid)],|r|r.get::<_,Option<String>>(0)).optional().ok().flatten().flatten().unwrap_or_default();if cookie.is_empty()||cookie!=head||cookie!=stored{Err(err(403,"Invalid CSRF token"))}else{Ok(())}}
pub(crate) fn audit(c:&Cfg,event:&str,actor:&str,ip:&str,detail:&str){let x=conn(c);let ts=now();let key=envs("DASHBOARD_AUDIT_HMAC_KEY","");let chain=if key.is_empty(){String::new()}else{let prev:String=x.query_row("SELECT COALESCE(hmac,'') FROM audit_log ORDER BY id DESC LIMIT 1",[],|r|r.get(0)).unwrap_or_default();let msg=format!("{}{}{}{}{}{}",prev,ts,event,actor,ip,detail);let mut kb=key.as_bytes().to_vec();if kb.len()>64{kb=Sha256::digest(&kb).to_vec();}kb.resize(64,0);let ipad:Vec<u8>=kb.iter().map(|b|b^0x36).collect();let opad:Vec<u8>=kb.iter().map(|b|b^0x5c).collect();let mut h=Sha256::new();h.update(&ipad);h.update(msg.as_bytes());let inner=h.finalize();let mut h2=Sha256::new();h2.update(&opad);h2.update(inner);hex(&h2.finalize())};let _=x.execute("INSERT INTO audit_log(ts,event,actor,ip,detail,hmac) VALUES(?,?,?,?,?,?)",params![ts,event,actor,ip,detail,chain]);}
pub(crate) fn create_session(c:&Cfg,ip:&str,ua:&str)->(String,String){let sid=token();let csrf=token();let ts=now();let x=conn(c);let _=x.execute("UPDATE sessions SET revoked=1 WHERE revoked=0 AND (expires_at<=? OR last_seen<=?)",params![ts,ts-envi("DASHBOARD_SESSION_IDLE",1800)]);let active:i64=x.query_row("SELECT COUNT(*) FROM sessions WHERE revoked=0",[],|r|r.get(0)).unwrap_or(0);let max=envi("DASHBOARD_MAX_SESSIONS",5);if active>=max{let n=active-max+1;let _=x.execute("UPDATE sessions SET revoked=1 WHERE id IN (SELECT id FROM sessions WHERE revoked=0 AND (ip=? AND user_agent=? OR last_seen<=?) ORDER BY (ip=? AND user_agent=?) DESC,last_seen ASC LIMIT ?)",params![ip,&ua[..ua.len().min(300)],ts-600,ip,&ua[..ua.len().min(300)],n]);}x.execute("INSERT INTO sessions(id,created_at,last_seen,expires_at,ip,user_agent,revoked,csrf_token) VALUES(?,?,?,?,?,?,0,?)",params![hash_token(&sid),ts,ts,ts+envi("DASHBOARD_SESSION_ABS",43200),ip,&ua[..ua.len().min(300)],csrf]).unwrap();(sid,csrf)}
pub(crate) fn set_cookies(r:&mut Response,sid:&str,csrf:&str,secure:bool){let s=if secure{"; Secure"}else{""};let max=envi("DASHBOARD_SESSION_ABS",43200);r.headers_mut().append(header::SET_COOKIE,format!("atlas_session={}; HttpOnly; Max-Age={}; Path=/; SameSite=strict{s}",sid,max).parse().unwrap());r.headers_mut().append(header::SET_COOKIE,format!("atlas_csrf={}; Max-Age={}; Path=/; SameSite=strict{s}",csrf,max).parse().unwrap());}
pub(crate) fn admin(c:&Cfg)->Option<(String,String,String)>{conn(c).query_row("SELECT username,password_hash,COALESCE(email,'') FROM admin WHERE id=1",[],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).optional().ok().flatten()}
pub(crate) fn lockout(c:&Cfg,ip:&str)->i64{let x=conn(c);let after:i64=x.query_row("SELECT COALESCE(MAX(id),0) FROM login_attempt WHERE ip=? AND ok=1",params![ip],|r|r.get(0)).unwrap_or(0);let n:i64=x.query_row("SELECT COUNT(*) FROM login_attempt WHERE ip=? AND ts>? AND ok=0 AND id>?",params![ip,now()-3600,after],|r|r.get(0)).unwrap_or(0);let dur=if n>=20{envi("DASHBOARD_LOCKOUT_3",300)}else if n>=10{envi("DASHBOARD_LOCKOUT_2",180)}else if n>=5{envi("DASHBOARD_LOCKOUT_1",60)}else{0};if dur==0{return 0;}let last:i64=x.query_row("SELECT COALESCE(MAX(ts),0) FROM login_attempt WHERE ip=? AND ok=0 AND id>?",params![ip,after],|r|r.get(0)).unwrap_or(0);(dur-(now()-last)).max(0)}
async fn health()->Response{Json(json!({"status":"ok","service":"atlas-dashboard"})).into_response()}
async fn security_txt()->Response{let mut r=Response::new(Body::from(format!("Contact: mailto:{}\nExpires: 2026-12-31T23:59:59.000Z\nPreferred-Languages: en\nCanonical: https://atlas.local/.well-known/security.txt\nPolicy: https://atlas.local/security\n",envs("DASHBOARD_SECURITY_CONTACT","security@atlas.local"))));r.headers_mut().insert(header::CONTENT_TYPE,"text/plain; charset=utf-8".parse().unwrap());r}
async fn auth_status(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));let adm=admin(&app.cfg);let sid=cookies(&h).get("atlas_session").cloned().unwrap_or_default();let auth=adm.is_some()&&valid_session(&app.cfg,&sid,&ip).is_some();cached(&h,json!({"configured":adm.is_some(),"authenticated":auth,"login_retry_after":if adm.is_some()&&!auth{lockout(&app.cfg,&ip)}else{0}}),0,vec![])}
#[derive(Deserialize,Default)] struct Login{#[serde(default)]identifier:String,#[serde(default)]username:String,#[serde(default)]email:String,#[serde(default)]password:String}
async fn login(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>,Json(b):Json<Login>)->Response{let ip=client_ip(&h,&peer(ci));let wait=lockout(&app.cfg,&ip);if wait>0{let mut r=err(429,"Too many attempts. Try again later.");r.headers_mut().insert(header::RETRY_AFTER,wait.to_string().parse().unwrap());return r;}let Some((user,hash,email))=admin(&app.cfg)else{return err(409,"Not configured")};let ident=if !b.identifier.is_empty(){b.identifier}else if !b.username.is_empty(){b.username}else{b.email}.trim().to_lowercase();let ident_ok=!ident.is_empty()&&(ident==user.to_lowercase()||ident==email.to_lowercase());let ok=ident_ok&&PasswordHash::new(&hash).map(|ph|Argon2::default().verify_password(b.password.as_bytes(),&ph).is_ok()).unwrap_or(false);let x=conn(&app.cfg);let _=x.execute("INSERT INTO login_attempt(ts,ip,username,ok) VALUES(?,?,?,?)",params![now(),ip,&ident[..ident.len().min(120)],ok as i64]);let _=x.execute("DELETE FROM login_attempt WHERE ts<?",params![now()-86400]);if !ok{audit(&app.cfg,"login_failed","",&ip,"");return err(401,"Invalid credentials");}if let Some(old)=cookies(&h).get("atlas_session"){let _=x.execute("UPDATE sessions SET revoked=1 WHERE id=?",params![hash_token(old)]);}let ua=h.get(header::USER_AGENT).and_then(|v|v.to_str().ok()).unwrap_or("");let(sid,csrf)=create_session(&app.cfg,&ip,ua);audit(&app.cfg,"login_success",&user,&ip,"");let mut r=Json(json!({"ok":true,"csrf_token":csrf})).into_response();set_cookies(&mut r,&sid,&csrf,app.cfg.tls);r}
async fn setup()->Response{err(410,"Atlas is not configured yet. Run the setup wizard on this machine (`atlas install` or `./install.sh`) to create the administrator, then reload this page.")}
async fn logout(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));if let Some(sid)=cookies(&h).get("atlas_session"){let x=conn(&app.cfg);if x.execute("UPDATE sessions SET revoked=1 WHERE id=? AND revoked=0",params![hash_token(sid)]).unwrap_or(0)>0{audit(&app.cfg,"logout","",&ip,"");}}let mut r=Json(json!({"ok":true})).into_response();let s=if app.cfg.tls{"; Secure"}else{""};r.headers_mut().append(header::SET_COOKIE,format!("atlas_session=; expires=Thu, 01 Jan 1970 00:00:00 GMT; HttpOnly; Max-Age=0; Path=/; SameSite=strict{s}").parse().unwrap());r.headers_mut().append(header::SET_COOKIE,format!("atlas_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; Path=/; SameSite=strict{s}").parse().unwrap());r}
// ---------------------------------------------------------------------------
// Local-session token (TUI bootstrap) — deps.py + routers/auth.py parity.
//
// Loopback alone is not a credential: nginx and the Atlas tunnel also
// peer from 127.0.0.1, and any local process could reach this port.
// The caller must be direct loopback with NO tunnel/forwarding
// markers AND present X-Atlas-Local-Token matching the 0600 token
// file in the dashboard data dir (or the operator opted into
// loopback-only trust via ATLAS_ALLOW_LOCAL_SESSION=1). Tunnel /
// forwarding markers deny unconditionally, token or not.
pub(crate) fn local_token_path(c:&Cfg)->PathBuf{
    let explicit=envs("DASHBOARD_LOCAL_TOKEN_FILE","");
    if !explicit.is_empty(){PathBuf::from(explicit)}else{c.data.join("local_token")}
}
/// Return the local-session token, generating it 0600 if absent.
/// An existing token (>=32 chars) is kept and re-tightened to 0600;
/// a missing/empty/short one is replaced atomically. A symlinked
/// token path is refused outright (fail closed) rather than followed.
pub(crate) fn ensure_local_token_at(path:&FsPath)->Result<String,String>{
    use std::os::unix::fs::PermissionsExt as _;
    if let Some(parent)=path.parent(){
        if !parent.as_os_str().is_empty(){
            std::fs::create_dir_all(parent).map_err(|e|e.to_string())?;
            let _=std::fs::set_permissions(parent,std::fs::Permissions::from_mode(0o700));
        }
    }
    match std::fs::symlink_metadata(path){
        Ok(md)=>{
            if md.file_type().is_symlink()||!md.is_file(){
                return Err(format!("local token path is not a regular file: {}",path.display()));
            }
            let existing=std::fs::read_to_string(path).map_err(|e|e.to_string())?;
            let existing=existing.trim().to_string();
            if existing.len()>=32{
                let _=std::fs::set_permissions(path,std::fs::Permissions::from_mode(0o600));
                return Ok(existing);
            }
        }
        Err(e) if e.kind()==std::io::ErrorKind::NotFound=>{}
        Err(e)=>return Err(e.to_string()),
    }
    let fresh=token();
    let parent=path.parent().map(|p|p.to_path_buf()).unwrap_or_else(||PathBuf::from("."));
    let tmp=parent.join(format!(".local_token.{}.{}.tmp",std::process::id(),uid()));
    let write_tmp=||->Result<(),String>{
        use std::io::Write as _;
        let mut f=std::fs::OpenOptions::new().write(true).create_new(true).open(&tmp)
            .map_err(|e|e.to_string())?;
        f.set_permissions(std::fs::Permissions::from_mode(0o600)).map_err(|e|e.to_string())?;
        f.write_all(fresh.as_bytes()).map_err(|e|e.to_string())?;
        f.write_all(b"\n").map_err(|e|e.to_string())?;
        f.sync_all().map_err(|e|e.to_string())?;
        Ok(())
    };
    if let Err(e)=write_tmp(){
        let _=std::fs::remove_file(&tmp);
        return Err(e);
    }
    if let Err(e)=std::fs::rename(&tmp,path){
        let _=std::fs::remove_file(&tmp);
        return Err(e.to_string());
    }
    let _=std::fs::set_permissions(path,std::fs::Permissions::from_mode(0o600));
    Ok(fresh)
}
pub(crate) fn ensure_local_token(c:&Cfg)->Result<String,String>{
    ensure_local_token_at(&local_token_path(c))
}
fn ct_eq(a:&[u8],b:&[u8])->bool{
    // hmac.compare_digest equivalent for our purposes.
    let mut diff=(a.len()^b.len()) as u8;
    for i in 0..a.len().max(b.len()){
        diff|=a.get(i).copied().unwrap_or(0)^b.get(i).copied().unwrap_or(0);
    }
    diff==0
}
const PROXY_HEADERS:&[&str]=&[
    "x-forwarded-for","x-real-ip","forwarded","via",
    "x-forwarded-host","x-forwarded-proto","x-forwarded-port",
    "x-forwarded-server","x-original-forwarded-for","x-client-ip",
    "true-client-ip","cf-connecting-ip","x-cluster-client-ip",
    // Atlas tunnel markers: the tunnel peers from loopback like
    // nginx, so its stamps deny local trust exactly like
    // forwarding headers.
    "x-atlas-tunnel","x-atlas-client-ip",
];
pub(crate) fn has_proxy_header(h:&HeaderMap)->bool{
    h.keys().any(|k|{
        let n=k.as_str();
        PROXY_HEADERS.contains(&n)||n.starts_with("x-forwarded-")
    })
}
pub(crate) fn is_direct_loopback(peer_ip:&str,h:&HeaderMap)->bool{
    peer_ip.parse::<std::net::IpAddr>().map(|ip|ip.is_loopback()).unwrap_or(false)
        &&!has_proxy_header(h)
}
pub(crate) fn local_token_valid(c:&Cfg,h:&HeaderMap)->bool{
    let supplied=h.get("x-atlas-local-token").and_then(|v|v.to_str().ok())
        .unwrap_or("").trim();
    if supplied.is_empty(){return false;}
    // Unreadable token file: fail closed.
    match ensure_local_token(c){
        Ok(expected)=>ct_eq(supplied.as_bytes(),expected.as_bytes()),
        Err(_)=>false,
    }
}
pub(crate) fn local_session_allowed(c:&Cfg,peer_ip:&str,h:&HeaderMap)->bool{
    if !is_direct_loopback(peer_ip,h){return false;}
    if local_token_valid(c,h){return true;}
    matches!(envs("ATLAS_ALLOW_LOCAL_SESSION","").trim().to_lowercase().as_str(),
             "1"|"true"|"yes"|"on")
}
/// DB-backed fixed-window rate limit (deps.rate_limit /
/// security.rate_limit_check): bucket rl:{ip}:{route}:{limit}:{window}.
pub(crate) fn rate_limit_db(c:&Cfg,ip:&str,route:&str,limit:i64,window:i64)->Option<Response>{
    let ts=now();
    let ws=ts-ts.rem_euclid(window);
    let key=format!("rl:{ip}:{route}:{limit}:{window}");
    let x=conn(c);
    let _=x.execute_batch("CREATE TABLE IF NOT EXISTS rate_limit(key TEXT NOT NULL,window_start INTEGER NOT NULL,count INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(key,window_start));");
    let _=x.execute("INSERT INTO rate_limit(key,window_start,count) VALUES(?,?,1) ON CONFLICT(key,window_start) DO UPDATE SET count=count+1",params![key,ws]);
    let _=x.execute("DELETE FROM rate_limit WHERE window_start<?",params![ts-3600]);
    let count:i64=x.query_row("SELECT count FROM rate_limit WHERE key=? AND window_start=?",params![key,ws],|r|r.get(0)).unwrap_or(1);
    if count>limit{
        let mut r=err(429,"Rate limit exceeded. Try again later.");
        r.headers_mut().insert(header::RETRY_AFTER,(ws+window-ts).max(1).to_string().parse().unwrap());
        r.headers_mut().insert("x-ratelimit-limit",limit.to_string().parse().unwrap());
        r.headers_mut().insert("x-ratelimit-remaining","0".parse().unwrap());
        return Some(r);
    }
    None
}
/// Passwordless session for local clients holding the token (the
/// TUI). Like every session, it needs no password reauth for any
/// action. Cookies are never Secure: this session is minted over
/// plain-HTTP loopback and a Secure cookie would never be sent
/// back over http://127.0.0.1.
async fn local_session(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{
    let peer_ip=peer(ci);
    if !local_session_allowed(&app.cfg,&peer_ip,&h){
        audit(&app.cfg,"local_session_denied","",&client_ip(&h,&peer_ip),"");
        return err(403,"Local session denied");
    }
    if let Some(r)=rate_limit_db(&app.cfg,&client_ip(&h,&peer_ip),"/api/auth/local-session",10,60){
        return r;
    }
    let Some((user,_,_))=admin(&app.cfg)else{return err(409,"Not configured")};
    if let Some(old)=cookies(&h).get("atlas_session"){
        let _=conn(&app.cfg).execute("UPDATE sessions SET revoked=1 WHERE id=?",params![hash_token(old)]);
    }
    let ua=h.get(header::USER_AGENT).and_then(|v|v.to_str().ok()).unwrap_or("");
    let (sid,csrf)=create_session(&app.cfg,&peer_ip,ua);
    audit(&app.cfg,"local_session",&user,&peer_ip,"");
    let mut r=Json(json!({"ok":true,"csrf_token":csrf,"local":true,"username":user})).into_response();
    set_cookies(&mut r,&sid,&csrf,false);
    r
}
async fn me(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));let sess=match require(&app,&h,&ip){Ok(s)=>s,Err(r)=>return r};let(user,_,email)=admin(&app.cfg).unwrap_or(("admin".into(),"".into(),"".into()));let mut csrf=sess.csrf.clone();if csrf.is_empty(){csrf=token();let sid=cookies(&h).get("atlas_session").cloned().unwrap_or_default();let _=conn(&app.cfg).execute("UPDATE sessions SET csrf_token=? WHERE id=? AND revoked=0",params![csrf,hash_token(&sid)]);}let s=if app.cfg.tls{"; Secure"}else{""};cached(&h,json!({"username":user,"email":email,"session":{"created_at":sess.created,"expires_at":sess.expires,"ip":sess.ip},"csrf_token":csrf}),0,vec![("set-cookie".into(),format!("atlas_csrf={}; Max-Age={}; Path=/; SameSite=strict{s}",csrf,envi("DASHBOARD_SESSION_ABS",43200)))])}
fn appearance_defaults()->Map<String,Value>{serde_json::from_value(json!({"theme":"atlas","accent":null,"font":"geist","textSize":1,"cursor":"default","glow":0.6,"density":"comfortable","background":null,"surface":null,"text":null,"border":null,"diffAdd":null,"diffDel":null,"diffAddBg":null,"diffDelBg":null,"bubble":null,"codeBg":null,"success":null,"warning":null,"error":null,"info":null,"radius":1,"sidebarWidth":248,"motion":"full"})).unwrap()}
pub(crate) fn appearance_read(c:&Cfg)->Value{let x=conn(c);let _=x.execute_batch("CREATE TABLE IF NOT EXISTS appearance_state(id INTEGER PRIMARY KEY CHECK(id=1),appearance TEXT NOT NULL DEFAULT '{}',updated_at INTEGER NOT NULL DEFAULT 0);");let mut out=appearance_defaults();if let Ok(Some(raw))=x.query_row("SELECT appearance FROM appearance_state WHERE id=1",[],|r|r.get::<_,String>(0)).optional(){if let Ok(Value::Object(stored))=serde_json::from_str::<Value>(&raw){for(k,v)in stored{if out.contains_key(&k){out.insert(k,v);}}}}Value::Object(out)}
async fn appearance_get(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}Json(json!({"appearance":appearance_read(&app.cfg)})).into_response()}
async fn appearance_post(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>,Json(b):Json<Value>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}if let Err(r)=require_csrf(&app,&h){return r;}let Some(obj)=b.as_object()else{return err(422,"Request body must be an object")};let unknown:Vec<String>=obj.keys().filter(|k|*k!="appearance").cloned().collect();if !unknown.is_empty(){return err(422,&format!("Unknown field(s): {}",unknown.join(", ")));}let Some(Value::Object(patch))=obj.get("appearance")else{return err(422,"Missing 'appearance' object")};let mut cur=match appearance_read(&app.cfg){Value::Object(m)=>m,_=>appearance_defaults()};for(k,v)in patch{if !cur.contains_key(k){return err(422,&format!("Unknown appearance field(s): {}",k));}cur.insert(k.clone(),v.clone());}let saved=Value::Object(cur);let x=conn(&app.cfg);let _=x.execute("INSERT INTO appearance_state(id,appearance,updated_at) VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET appearance=excluded.appearance,updated_at=excluded.updated_at",params![saved.to_string(),now()]);let detail={let order=["theme","accent","font","textSize","cursor","glow","density","background","surface","text","border","diffAdd","diffDel","diffAddBg","diffDelBg","bubble","codeBg","success","warning","error","info","radius","sidebarWidth","motion"];let o=saved.as_object();order.iter().filter_map(|k|o.and_then(|m|m.get(*k)).map(|v|format!("{}={}",k,match v{Value::Null=>"None".to_string(),Value::Bool(b)=>if *b{"True".into()}else{"False".into()},Value::String(t)=>t.clone(),other=>other.to_string()}))).collect::<Vec<_>>().join(" ")};audit(&app.cfg,"appearance_updated","",&ip,&detail);Json(json!({"appearance":saved})).into_response()}
fn mime(p:&FsPath)->&'static str{match p.extension().and_then(|x|x.to_str()).unwrap_or(""){"js"=>"text/javascript; charset=utf-8","css"=>"text/css; charset=utf-8","html"=>"text/html; charset=utf-8","json"=>"application/json","svg"=>"image/svg+xml","webmanifest"=>"application/manifest+json","png"=>"image/png","ico"=>"image/x-icon","woff2"=>"font/woff2",_=>"application/octet-stream"}}
fn static_file(h:&HeaderMap,target:&FsPath,cache:Option<&str>,pre:bool)->Response{let mut selected=target.to_path_buf();let mut enc=None;if pre&&h.get(header::RANGE).is_none(){let ae=h.get(header::ACCEPT_ENCODING).and_then(|v|v.to_str().ok()).unwrap_or("");for(coding,suf)in[("br",".br"),("gzip",".gz")]{if ae.split(',').any(|p|p.trim().starts_with(coding)){let v=PathBuf::from(format!("{}{}",target.display(),suf));if v.is_file(){selected=v;enc=Some(coding);break;}}}}let Ok(meta)=std::fs::metadata(&selected)else{return err(404,"")};let mtime=meta.modified().unwrap().duration_since(UNIX_EPOCH).unwrap().as_secs_f64();let etag=format!("\"{:x}\"",md5::compute(format!("{}-{}",mtime,meta.len())));let inm=h.get("if-none-match").and_then(|v|v.to_str().ok()).unwrap_or("");let matched=inm.split(',').any(|c|c.trim()=="*"||c.trim().trim_start_matches("W/").trim()==etag);let mut r=if matched{let mut x=Response::new(Body::empty());*x.status_mut()=StatusCode::NOT_MODIFIED;x}else{match std::fs::read(&selected){Ok(b)=>Response::new(Body::from(b)),Err(_)=>return err(404,"")}};let hh=r.headers_mut();hh.insert(header::ETAG,etag.parse().unwrap());hh.insert(header::VARY,"Accept-Encoding".parse().unwrap());if !matched{hh.insert(header::CONTENT_TYPE,mime(target).parse().unwrap());}if let Some(c)=cache{hh.insert(header::CACHE_CONTROL,c.parse().unwrap());}if let Some(e)=enc{hh.insert(header::CONTENT_ENCODING,e.parse().unwrap());}r}
async fn asset(State(app):State<App>,Path(p):Path<String>,h:HeaderMap)->Response{let base=app.cfg.dist.join("assets");let target=base.join(&p);let Ok(tb)=target.canonicalize()else{return err(404,"")};let Ok(bb)=base.canonicalize()else{return err(404,"")};if !tb.starts_with(bb){return err(404,"");}static_file(&h,&tb,Some("public, max-age=31536000, immutable"),true)}
async fn spa(State(app):State<App>,uri:Uri,h:HeaderMap)->Response{let p=uri.path().trim_start_matches('/');if p=="api"||p=="atlas/api"||p.starts_with("api/")||p.starts_with("atlas/api/"){return err(404,"");}let target=app.cfg.dist.join(p);if !p.is_empty()&&target.is_file(){if let Ok(tb)=target.canonicalize(){if tb.starts_with(app.cfg.dist.canonicalize().unwrap_or(app.cfg.dist.clone())){let cache=if matches!(p,"sw.js"|"manifest.webmanifest"|"index.html"|"offline.html"){Some("no-cache, must-revalidate")}else{None};let mut r=static_file(&h,&tb,cache,p!="sw.js");if p=="sw.js"{r.headers_mut().insert("service-worker-allowed","/".parse().unwrap());}return r;}}}static_file(&h,&app.cfg.dist.join("index.html"),Some("no-cache, must-revalidate"),true)}

pub(crate) fn rows_json(c:&Cfg,sql:&str)->Vec<Value>{let x=conn(c);let Ok(mut st)=x.prepare(sql)else{return vec![]};let cols:Vec<String>=st.column_names().iter().map(|s|s.to_string()).collect();let Ok(rs)=st.query_map([],|r|{let mut m=Map::new();for(i,k)in cols.iter().enumerate(){let v:Value=match r.get_ref(i).unwrap(){rusqlite::types::ValueRef::Null=>Value::Null,rusqlite::types::ValueRef::Integer(n)=>json!(n),rusqlite::types::ValueRef::Real(n)=>json!(n),rusqlite::types::ValueRef::Text(t)=>json!(String::from_utf8_lossy(t)),rusqlite::types::ValueRef::Blob(b)=>json!(b.len())};m.insert(k.clone(),v);}Ok(Value::Object(m))})else{return vec![]};rs.filter_map(|r|r.ok()).collect()}
fn query_param(uri: &Uri, name: &str) -> String {
    uri.query().unwrap_or("").split('&').find_map(|kv| {
        let (k, v) = kv.split_once('=')?;
        if k == name { Some(v.replace('+', " ")) } else { None }
    }).unwrap_or_default()
}
async fn sessions_list(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>,uri:Uri)->Response{
    let ip=client_ip(&h,&peer(ci));
    if let Err(r)=require(&app,&h,&ip){return r;}
    phase3::ensure_schema(&app.cfg);
    let agent=query_param(&uri,"agent");
    if !agent.is_empty() && !phase3::RUNNABLE.contains(&agent.as_str()){
        return err(400,&format!("unknown agent {agent:?}"));
    }
    let limit=query_param(&uri,"limit").parse::<i64>().unwrap_or(20).clamp(1,100);
    let offset=query_param(&uri,"offset").parse::<i64>().unwrap_or(0).max(0);
    let owner=phase3::owner_of(&app,&h);
    let busy=phase3::busy_ids();
    let mut owned:Vec<Value>=rows_json(&app.cfg,
        "SELECT s.id,s.agent,s.title,s.model,s.cwd,s.status,s.agent_ref,s.turn_id,s.permission_mode,s.effort,s.created_at,s.updated_at,s.owner,s.folder,COALESCE((SELECT MAX(ts) FROM chat_message m WHERE m.session_id=s.id),s.updated_at) AS activity_at,EXISTS(SELECT 1 FROM chat_message m WHERE m.session_id=s.id) AS has_messages FROM chat_session s ORDER BY activity_at DESC LIMIT 1000")
        .into_iter()
        .filter(|s| phase3::is_owner(&app.cfg,s["owner"].as_str().unwrap_or(""),&owner))
        .filter(|s| agent.is_empty() || s["agent"].as_str()==Some(agent.as_str()))
        .filter(|s| !s["agent_ref"].as_str().unwrap_or("").is_empty() || s["has_messages"].as_i64().unwrap_or(0)!=0)
        .collect();
    for s in owned.iter_mut(){
        if let Some(o)=s.as_object_mut(){
            let id=o["id"].as_str().unwrap_or("").to_string();
            o.remove("owner");
            o.remove("has_messages");
            o.insert("source".into(),json!("owned"));
            o.insert("queued".into(),json!(phase3::queued_count(&id)));
            if busy.contains(&id){o.insert("status".into(),json!("active"));}
        }
    }
    let owned_total=owned.len();
    let known:Vec<(String,String)>=owned.iter().filter_map(|s|{
        let r=s["agent_ref"].as_str().unwrap_or("");
        if r.is_empty(){None}else{Some((s["agent"].as_str().unwrap_or("").to_string(),r.to_string()))}
    }).collect();
    let scan_depth=(offset+limit+10).min(1000);
    let mut discovered=if agent=="atlas"{Vec::new()}
        else if agent.is_empty(){phase3::discover_all(scan_depth)}
        else{phase3::discover(&agent,scan_depth)};
    discovered.retain(|d|!known.contains(&(
        d["agent"].as_str().unwrap_or("").to_string(),
        d["id"].as_str().unwrap_or("").to_string())));
    for d in discovered.iter_mut(){
        if let Some(o)=d.as_object_mut(){
            let updated=o["updated_at"].as_i64().unwrap_or(0);
            o.insert("activity_at".into(),json!(updated));
            o.insert("history".into(),json!(true));
        }
    }
    let discovered_total=discovered.len();
    let mut merged=owned;
    merged.extend(discovered);
    merged.sort_by(|a,b|{
        b["activity_at"].as_i64().unwrap_or(0).cmp(&a["activity_at"].as_i64().unwrap_or(0))
            .then_with(||b["id"].as_str().unwrap_or("").cmp(a["id"].as_str().unwrap_or("")))
    });
    let total=owned_total+discovered_total;
    let page:Vec<Value>=merged.into_iter().skip(offset as usize).take(limit as usize).collect();
    let mut r=cached(&h,json!({"sessions":page,"busy":phase3::busy_ids(),"discovered":discovered_total,"discovery_error":"","has_more":offset+limit<(total as i64),"limit":limit,"offset":offset,"owned":owned_total,"stale":false,"total":total}),2,vec![]);
    r.headers_mut().insert(header::CACHE_CONTROL,"private, max-age=2, stale-while-revalidate=30".parse().unwrap());
    r
}
async fn settings_get(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}Json(json!({"settings":phase3::merged_settings(&app.cfg)})).into_response()}
async fn notifications_get(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}let notes=rows_json(&app.cfg,"SELECT * FROM chat_notification ORDER BY ts DESC LIMIT 200");let unread=notes.iter().filter(|n|n["read"].as_i64().unwrap_or(0)==0).count();Json(json!({"notifications":notes,"unread":unread})).into_response()}
async fn folders_get(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}let home=envs("HOME","/root");let owner=phase3::owner_of(&app,&h);let mut recents:Vec<Value>=rows_json(&app.cfg,&format!("SELECT path FROM chat_recent_folder WHERE owner='{}' ORDER BY used_at DESC LIMIT 20",owner.replace('\'',""))).iter().map(|r|json!({"path":r["path"],"name":r["path"].as_str().unwrap_or("").rsplit('/').next().unwrap_or(""),"display":r["path"].as_str().unwrap_or("").replacen(&home,"~",1)})).collect();if recents.is_empty(){recents=rows_json(&app.cfg,"SELECT path FROM chat_recent_folder ORDER BY ts DESC LIMIT 20").iter().map(|r|json!({"path":r["path"],"name":r["path"].as_str().unwrap_or("").rsplit('/').next().unwrap_or(""),"display":r["path"].as_str().unwrap_or("").replacen(&home,"~",1)})).collect();}let project=format!("{}/project",home);let default=recents.first().and_then(|r|r["path"].as_str().map(|x|x.to_string())).unwrap_or_else(||if FsPath::new(&project).is_dir(){project}else{home.clone()});Json(json!({"username":envs("USER","root"),"home":home,"default":default,"recents":recents})).into_response()}
async fn approval_rules_get(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}Json(json!({"rules":rows_json(&app.cfg,"SELECT * FROM chat_approval_rule ORDER BY created_at DESC")})).into_response()}
async fn agents_get(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}let home=envs("HOME","/root");let path=envs("PATH","");let which=|exe:&str|->bool{path.split(':').any(|d|FsPath::new(d).join(exe).is_file())||FsPath::new(&home).join(".local/bin").join(exe).is_file()};let defs=[("claude","Claude Code"),("codex","Codex CLI"),("hermes","Hermes Agent"),("opencode","OpenCode"),("pi","Pi")];let mut agents=vec![json!({"name":"atlas","display":"Atlas","installed":true,"configured":true,"operator":true})];for(name,display)in defs{let mut item=json!({"name":name,"display":display,"installed":which(name),"configured":false});if name=="codex"{let auth=if std::env::var("OPENAI_API_KEY").map(|v|!v.is_empty()).unwrap_or(false){"env_key"}else if FsPath::new(&home).join(".codex/auth.json").is_file(){"auth.json"}else{"no auth found (no env_key, no auth.json)"};item["auth_source"]=json!(auth);item["binary"]=json!(if which("codex"){path.split(':').find(|d|FsPath::new(d).join("codex").is_file()).map(|d|format!("{}/codex",d)).unwrap_or_default()}else{String::new()});}agents.push(item);}let proxy_url=envs("ATLAS_PROXY_URL","http://127.0.0.1:8788");let proxy_addr=proxy_url.split("://").nth(1).unwrap_or("127.0.0.1:8788").split('/').next().unwrap_or("127.0.0.1:8788").to_string();let proxy_up=proxy_addr.parse::<std::net::SocketAddr>().map(|a|std::net::TcpStream::connect_timeout(&a,std::time::Duration::from_millis(300)).is_ok()).unwrap_or(false);let body=json!({"agents":agents,"proxy":{"reachable":proxy_up,"running":proxy_up}});let mut r=cached(&h,body,3,vec![]);r.headers_mut().insert(header::CACHE_CONTROL,"private, max-age=3, stale-while-revalidate=30".parse().unwrap());r}

pub(crate) fn uid()->String{let mut b=[0u8;8];OsRng.fill_bytes(&mut b);hex(&b)}
async fn session_create(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>,Json(b):Json<Value>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}if let Err(r)=require_csrf(&app,&h){return r;}let agent=b["agent"].as_str().unwrap_or("");if !["atlas","claude","codex","hermes","opencode","pi"].contains(&agent){return err(400,&format!("unknown agent {:?} (expected one of: atlas, claude, codex, hermes, opencode, pi)",agent));}let id=uid();let ts=now();let owner=phase3::owner_of(&app,&h);let home=envs("HOME","/root");let cwd_in=b["cwd"].as_str().unwrap_or("");let cwd=if cwd_in.trim().is_empty(){let project=format!("{}/project",home);if FsPath::new(&project).is_dir(){project}else{home}}else{cwd_in.to_string()};let title_in=b["title"].as_str().unwrap_or("");let title=if title_in.is_empty(){format!("{} session",agent)}else{title_in.to_string()};let mode_in=b["permission_mode"].as_str().unwrap_or("");let mode=if mode_in.is_empty(){"approve_for_me"}else{mode_in};let model=b["model"].as_str().unwrap_or("");let effort=b["effort"].as_str().unwrap_or("");let x=conn(&app.cfg);phase3::ensure_schema(&app.cfg);let _=x.execute("INSERT INTO chat_session(id,agent,title,model,cwd,status,created_at,updated_at,permission_mode,effort,owner) VALUES(?,?,?,?,?,'idle',?,?,?,?,?)",params![id,agent,title,model,cwd,ts,ts,mode,effort,owner]);let _=x.execute("INSERT INTO chat_recent_folder(owner,path,ts,used_at) VALUES(?,?,?,?) ON CONFLICT(owner,path) DO UPDATE SET ts=excluded.ts,used_at=excluded.used_at",params![owner,cwd,ts,ts]);Json(json!({"session":{"id":id,"agent":agent,"title":title,"model":model,"cwd":cwd,"status":"idle","agent_ref":"","turn_id":"","permission_mode":mode,"effort":effort,"created_at":ts,"updated_at":ts}})).into_response()}
async fn session_detail(State(app):State<App>,Path(sid):Path<String>,h:HeaderMap,ci:ConnectInfo<SocketAddr>,uri:Uri)->Response{
    let ip=client_ip(&h,&peer(ci));
    if let Err(r)=require(&app,&h,&ip){return r;}
    phase3::ensure_schema(&app.cfg);
    let agent=query_param(&uri,"agent");
    if !agent.is_empty() && !phase3::RUNNABLE.contains(&agent.as_str()){
        return err(400,&format!("unknown agent {agent:?}"));
    }
    if sid.len()>256{return err(404,"unknown session");}
    let owner=phase3::owner_of(&app,&h);
    // Owned row by id, or by native agent_ref: tabs persisted while the
    // list was showing discovered ids must still open the adopted chat.
    let owned_id=phase3::session_row(&app.cfg,&sid)
        .map(|_|sid.clone())
        .or_else(||{
            let x=conn(&app.cfg);
            x.query_row(
                "SELECT id FROM chat_session WHERE agent_ref=? AND (?='' OR agent=?) ORDER BY updated_at DESC LIMIT 1",
                params![sid,agent,agent],|r|r.get::<_,String>(0)).ok()
        });
    if let Some(owned_id)=owned_id{
        if let Some(mut sess)=phase3::session_row(&app.cfg,&owned_id){
            if phase3::is_owner(&app.cfg,sess["owner"].as_str().unwrap_or(""),&owner){
                let msgs=rows_json(&app.cfg,&format!("SELECT * FROM chat_message WHERE session_id='{}' ORDER BY ts LIMIT 400",owned_id.replace('\'',"")));
                let events=rows_json(&app.cfg,&format!("SELECT * FROM chat_event WHERE session_id='{}' ORDER BY seq LIMIT 1000",owned_id.replace('\'',"")));
                if let Some(o)=sess.as_object_mut(){
                    o.remove("owner");
                    o.remove("archived");
                    o.insert("source".into(),json!("owned"));
                }
                if phase3::is_busy(&owned_id){
                    if let Some(o)=sess.as_object_mut(){o.insert("status".into(),json!("active"));}
                }
                return cached(&h,json!({"session":sess,"messages":msgs,"events":events,"queued":phase3::queued_count(&owned_id)}),0,vec![]);
            }
        }
    }
    // Not one of ours: read it as a discovered harness transcript, the
    // Python contract the frontend relies on (agent always passed).
    if phase3::HARNESS.contains(&agent.as_str()){
        let hist=phase3::read_history(&agent,&sid);
        if !hist.is_empty(){
            let meta=phase3::discover(&agent,1000).into_iter()
                .find(|d|d["id"].as_str()==Some(sid.as_str()));
            let title=meta.as_ref().and_then(|d|d["title"].as_str()).unwrap_or("").to_string();
            let cwd=meta.as_ref().and_then(|d|d["cwd"].as_str()).unwrap_or("").to_string();
            let updated=meta.as_ref().and_then(|d|d["updated_at"].as_i64()).unwrap_or(0);
            return cached(&h,json!({
                "session":{"id":sid,"agent":agent,"title":title,"model":"","cwd":cwd,
                           "status":"done","source":"history","history":true,
                           "resumable":true,"updated_at":updated,"activity_at":updated},
                "messages":hist,"events":[],"queued":0}),0,vec![]);
        }
    }
    err(404,"unknown session")
}
async fn session_message(State(app):State<App>,Path(sid):Path<String>,h:HeaderMap,ci:ConnectInfo<SocketAddr>,Json(b):Json<Value>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}if let Err(r)=require_csrf(&app,&h){return r;}let owner=phase3::owner_of(&app,&h);match phase3::dispatch_message(&app.cfg,&sid,&b,&owner){Ok(v)=>Json(v).into_response(),Err((code,msg))=>err(code,&msg)}}
async fn session_cancel(State(app):State<App>,Path(sid):Path<String>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}if let Err(r)=require_csrf(&app,&h){return r;}let _=phase3::cancel_turn(&app.cfg,&sid).await;let _=conn(&app.cfg).execute("UPDATE chat_session SET status='done',updated_at=? WHERE id=?",params![now(),sid]);Json(json!({"ok":true})).into_response()}
async fn session_delete(State(app):State<App>,Path(sid):Path<String>,h:HeaderMap,ci:ConnectInfo<SocketAddr>)->Response{let ip=client_ip(&h,&peer(ci));if let Err(r)=require(&app,&h,&ip){return r;}if let Err(r)=require_csrf(&app,&h){return r;}let _=phase3::cancel_and_wait(&app.cfg,&sid,5).await;phase3::forget_session(&app.cfg,&sid).await;let x=conn(&app.cfg);let _=x.execute("DELETE FROM chat_message WHERE session_id=?",params![sid]);let _=x.execute("DELETE FROM chat_event WHERE session_id=?",params![sid]);let _=x.execute("DELETE FROM chat_session WHERE id=?",params![sid]);Json(json!({"ok":true})).into_response()}
async fn chat_ws(State(app):State<App>,h:HeaderMap,ci:ConnectInfo<SocketAddr>,ws:WebSocketUpgrade)->Response{let ip=client_ip(&h,&peer(ci));let authed=require(&app,&h,&ip).is_ok();ws.on_upgrade(move|mut socket:WebSocket|async move{if !authed{let _=socket.send(Message::Close(Some(axum::extract::ws::CloseFrame{code:1008,reason:"".into()}))).await;return;}let mut rx=phase3::subscribe_frames();let mut subs:Vec<String>=vec![];loop{tokio::select!{msg=socket.recv()=>{match msg{Some(Ok(Message::Text(t)))=>{let v:Value=serde_json::from_str(&t).unwrap_or(json!({}));match v["t"].as_str().unwrap_or(""){"ping"=>{let _=socket.send(Message::Text(json!({"t":"pong"}).to_string().into())).await;}"subscribe"=>{let sid=v["sid"].as_str().unwrap_or("").to_string();let after=v["after"].as_i64().unwrap_or(0);if !subs.contains(&sid){subs.push(sid.clone());}for f in phase3::frames_since(&sid,after){let _=socket.send(Message::Text(f.to_string().into())).await;}let _=socket.send(Message::Text(json!({"t":"snapshot","sid":sid,"after":after}).to_string().into())).await;}"unsubscribe"=>{let sid=v["sid"].as_str().unwrap_or("");subs.retain(|x|x!=sid);}"terminal_input"=>{let tid=v["tid"].as_str().unwrap_or("");if let Some(d)=v["data"].as_str(){phase5::terminal_write(tid,d.as_bytes());}} _=>{}}}Some(Ok(Message::Ping(b)))=>{let _=socket.send(Message::Pong(b)).await;}Some(Ok(Message::Close(_)))|None=>break,_=>{}}}frame=rx.recv()=>{if let Ok(f)=frame{let sid=f["sid"].as_str().unwrap_or("").to_string();if sid.is_empty()||subs.contains(&sid)||subs.iter().any(|x|x=="__topics__"){if socket.send(Message::Text(f.to_string().into())).await.is_err(){break;}}}}}}})}
pub(crate) fn host_only(v:&str)->String{let v=v.trim().to_lowercase();if v.starts_with('['){v[1..].split(']').next().unwrap_or("").into()}else{v.split(':').next().unwrap_or("").trim_end_matches('.').into()}}
async fn guard(State(app):State<App>,req:Request<Body>,next:Next)->Response{let host=host_only(req.headers().get(header::HOST).and_then(|v|v.to_str().ok()).unwrap_or(""));if !host.is_empty()&&host!="testserver"&&!app.cfg.hosts.iter().any(|h|host_only(h)==host){return err(400,"Host not allowed");}if matches!(*req.method(),Method::POST|Method::PUT|Method::PATCH|Method::DELETE){if req.headers().get("sec-fetch-site").and_then(|v|v.to_str().ok())==Some("cross-site"){return err(403,"Cross-origin request blocked");}if let Some(origin)=req.headers().get(header::ORIGIN).and_then(|v|v.to_str().ok()){let oh=origin.split("://").nth(1).unwrap_or("").split('/').next().unwrap_or("");let oh=host_only(oh);if oh!=host&&host!="testserver"{return err(403,"Cross-origin request blocked");}}let path=req.uri().path().to_string();if path.starts_with("/api/"){let ct=req.headers().get(header::CONTENT_TYPE).and_then(|v|v.to_str().ok()).unwrap_or("").split(';').next().unwrap_or("").trim();let has=req.headers().get(header::CONTENT_LENGTH).and_then(|v|v.to_str().ok()).map(|v|v!="0").unwrap_or(false);if has&&ct!="application/json"&&!(path.ends_with("/voice/transcribe")||path.ends_with("/voice/transcribe/partial")){return err(415,"Content-Type must be application/json");}}}let req_method=req.method().clone();let req_path=req.uri().path().to_string();let rid=req.headers().get("x-request-id").and_then(|v|v.to_str().ok()).map(|s|s.to_string()).unwrap_or_else(||hex(&Sha256::digest(token().as_bytes()))[..16].into());let mut r=next.run(req).await;if r.status()==StatusCode::METHOD_NOT_ALLOWED{let mut e=err(405,"Method Not Allowed");e.headers_mut().insert(header::ALLOW,"GET".parse().unwrap());r=e;}else if r.status()==StatusCode::BAD_REQUEST&&req_path.starts_with("/api/")&&r.headers().get(header::CONTENT_TYPE).and_then(|v|v.to_str().ok()).map(|v|v.starts_with("text/plain")).unwrap_or(false){r=err(400,"The request data is invalid.");}let resp_status=r.status();let hh=r.headers_mut();hh.insert("x-request-id",rid.parse().unwrap());hh.insert(header::CONTENT_SECURITY_POLICY,"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; worker-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'; script-src-attr 'none'; upgrade-insecure-requests;".parse().unwrap());hh.insert("x-content-type-options","nosniff".parse().unwrap());hh.insert("x-frame-options","DENY".parse().unwrap());hh.insert(header::REFERRER_POLICY,"no-referrer".parse().unwrap());hh.insert("cross-origin-opener-policy","same-origin".parse().unwrap());hh.insert("cross-origin-resource-policy","same-origin".parse().unwrap());hh.insert("cross-origin-embedder-policy","require-corp".parse().unwrap());hh.insert("permissions-policy","geolocation=(), microphone=(self), camera=(), payment=(), usb=(), magnetometer=(), gyroscope=(), accelerometer=(), autoplay=(), encrypted-media=(), fullscreen=(), gamepad=(), midi=(), picture-in-picture=(), publickey-credentials-get=(), screen-wake-lock=(), sync-xhr=(), xr-spatial-tracking=()".parse().unwrap());hh.insert("x-permitted-cross-domain-policies","none".parse().unwrap());hh.insert("x-dns-prefetch-control","off".parse().unwrap());hh.insert("x-download-options","noopen".parse().unwrap());hh.insert("x-xss-protection","0".parse().unwrap());if req_method!=Method::HEAD&&resp_status!=StatusCode::NOT_MODIFIED{let v=hh.get(header::VARY).and_then(|x|x.to_str().ok()).unwrap_or("").to_string();let nv=if v.is_empty(){"Accept-Encoding".to_string()}else{format!("{}, Accept-Encoding",v)};hh.insert(header::VARY,nv.parse().unwrap());}hh.insert(header::SERVER,"atlas".parse().unwrap());if app.cfg.tls{hh.insert(header::STRICT_TRANSPORT_SECURITY,"max-age=31536000; includeSubDomains; preload".parse().unwrap());}r}
#[tokio::main] async fn main(){let c=cfg();init(&c);if let Err(e)=ensure_local_token(&c){eprintln!("local-session token unavailable; TUI local login disabled until the data dir is writable: {e}");}let app=App{cfg:c.clone(),rates:Arc::new(Mutex::new(HashMap::new()))};phase2::start_sampler(app.clone());let router=Router::new().route("/api/health",get(health)).route("/.well-known/security.txt",get(security_txt)).route("/api/auth/status",get(auth_status)).route("/api/setup/complete",post(setup)).route("/api/auth/login",post(login)).route("/api/auth/local-session",post(local_session)).route("/api/auth/logout",post(logout)).route("/api/auth/me",get(me)).route("/api/appearance",get(appearance_get).post(appearance_post)).route("/api/chat/sessions",get(sessions_list).post(session_create)).route("/api/chat/settings",get(settings_get)).route("/api/chat/notifications",get(notifications_get)).route("/api/chat/folders",get(folders_get)).route("/api/chat/approval-rules",get(approval_rules_get)).route("/api/chat/agents",get(agents_get)).route("/api/chat/sessions/{sid}",get(session_detail).delete(session_delete)).route("/api/chat/sessions/{sid}/message",post(session_message)).route("/api/chat/sessions/{sid}/cancel",post(session_cancel)).route("/api/chat/ws",get(chat_ws)).merge(phase2::routes()).merge(phase3::routes()).merge(phase4::routes()).merge(phase5::routes()).merge(phase6::routes()).route("/assets/{*path}",get(asset)).fallback(spa).layer(middleware::from_fn_with_state(app.clone(),guard)).with_state(app);operator::ensure_watcher_service(&c);let listener=tokio::net::TcpListener::bind(("127.0.0.1",c.port)).await.unwrap();println!("atlas-dashboard rust listening on 127.0.0.1:{}",c.port);axum::serve(listener,router.into_make_service_with_connect_info::<SocketAddr>()).await.unwrap();}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn etag_and_host() {
        assert_eq!(host_only("Example.COM:8080"), "example.com");
        assert_eq!(hash_token("x").len(), 64);
    }
    fn headers(pairs: &[(&str, &str)]) -> HeaderMap {
        let mut h = HeaderMap::new();
        for (k, v) in pairs {
            h.insert(
                axum::http::HeaderName::from_bytes(k.as_bytes()).unwrap(),
                v.parse().unwrap(),
            );
        }
        h
    }
    #[test]
    fn direct_loopback_only() {
        // tests/test_local_session.py parity.
        let empty = HeaderMap::new();
        assert!(is_direct_loopback("127.0.0.1", &empty));
        assert!(is_direct_loopback("::1", &empty));
        assert!(is_direct_loopback("127.0.0.53", &empty));
        assert!(!is_direct_loopback("203.0.113.9", &empty));
        assert!(!is_direct_loopback("192.168.1.5", &empty));
        assert!(!is_direct_loopback("unknown", &empty));
        for header in [
            "x-forwarded-for", "x-real-ip", "forwarded", "via",
            "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port",
            "x-atlas-tunnel", "x-atlas-client-ip", "cf-connecting-ip",
            "true-client-ip", "x-forwarded-server",
            "x-original-forwarded-for", "x-client-ip",
            "x-cluster-client-ip", "x-forwarded-anything",
        ] {
            assert!(
                !is_direct_loopback(
                    "127.0.0.1", &headers(&[(header, "203.0.113.9")])),
                "{header}");
        }
        // Spoofed loopback XFF still denied.
        assert!(!is_direct_loopback(
            "127.0.0.1", &headers(&[("x-forwarded-for", "127.0.0.1")])));
    }
    #[test]
    fn local_token_generated_0600_and_stable() {
        use std::os::unix::fs::PermissionsExt as _;
        let dir = std::env::temp_dir()
            .join(format!("atlas-local-token-test-{}", uid()));
        let path = dir.join("data/local_token");
        let token = ensure_local_token_at(&path).unwrap();
        assert!(token.len() >= 32);
        assert_eq!(
            std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600);
        assert_eq!(ensure_local_token_at(&path).unwrap(), token);
        // Short token is replaced; symlinked path is refused.
        std::fs::write(&path, "short\n").unwrap();
        let replaced = ensure_local_token_at(&path).unwrap();
        assert!(replaced.len() >= 32 && replaced != "short");
        let link = dir.join("link_token");
        std::os::unix::fs::symlink(&path, &link).unwrap();
        assert!(ensure_local_token_at(&link).is_err());
        std::fs::remove_dir_all(&dir).ok();
    }
    #[test]
    fn ct_eq_semantics() {
        assert!(ct_eq(b"abc", b"abc"));
        assert!(!ct_eq(b"abc", b"abd"));
        assert!(!ct_eq(b"abc", b"abcd"));
        assert!(!ct_eq(b"", b"x"));
    }
}
// Phase 2 read APIs appended in module scope via include pattern below.
