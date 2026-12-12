import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { searchLibrary, listFilters, listRecordingTasks, getRecordingStatus, getRecordingTask, getDocument, getDocumentInfo,
  extractImageUrlsFromHtml,
  bookInstitutionMeeting, formatInstitutionMeetingContent, resolveInstitutionChatId, BOOKING_API_PATH,
  compactSearchResult, documentMetadata, resultMatches, requireDatePair,
  createAccountManager, createMacOsKeychain, isValidKeychainAccount, quoteSecurityInteractiveArg,
  classifyUpstreamError, isQuotaOrRateLimitError,
  resolveEndpointQuotaType, formatSanitizedErrorSnippet, fetchWithToken, apiRequest, listAttachments,
  downloadDocument, authStatus, createHttpHandler, sendDefaultOpsAlert, TOOLS } from './server.mjs';

const row = (id, extra = {}) => ({id,doc_id:id,code:'summary',title:`Meeting ${id}`,publish_time:'2026-10-28 08:00:00',
  rank_date:'2026-10-28 14:56:43',institution_meeting_flag:true,personal_meeting_flag:false,
  owner_institution_id:null,type_show_name:'分析师纪要',...extra});
function pagingRequest(rows) {
  const requests=[];
  const request=async (path,options)=>{
    assert.equal(path,'/summary/search/list/new');
    const p=JSON.parse(options.body);requests.push(p);
    const start=p.search_after?.[0]||0,end=Math.min(rows.length,start+20);
    return {results:rows.slice(start,end),total:rows.length,search_after:end<rows.length?[end]:null,has_next_page:end<rows.length};
  };
  return {request,requests};
}

test('institution category keeps summary documents, original titles and provenance', async()=>{
  const r=row('290001790949577_inst_134249',{title:'GS Expert Call on Core Implications of Frontier Foundation Models on Robotics AI',institution_name:['Goldman Sachs']});
  const {request,requests}=pagingRequest([r]);
  const x=await searchLibrary({document_categories:['institution_meetings'],limit:5},request);
  assert.equal(x.returned,1);assert.equal(x.results[0].title,r.title);
  assert.equal(x.results[0].institution_meeting_flag,true);assert.equal(x.results[0].owner_institution_id,null);
  assert.equal(x.results[0].type_name,'分析师纪要');assert.deepEqual(x.results[0].sources,['Goldman Sachs']);
  assert.equal(x.results[0].document_code,'summary');assert.equal(requests[0].code,'institutionMeeting');
  assert.equal(requests[0].order_by,'-time');assert.equal(x.has_more,false);
});

test('paging different client limits preserves all rows and duplicate cursor requests are repeatable',async()=>{
  const rows=Array.from({length:1762},(_,i)=>row(`${i}_inst_134249`));
  const {request,requests}=pagingRequest(rows);let out=[],cursor;
  do {
    const args={meeting_scope:'institution',limit:out.length?50:5,...(cursor?{cursor}:{})};
    const page=await searchLibrary(args,request);out.push(...page.results.map(r=>r.doc_id));
    if (out.length===55) {
      const replay=await searchLibrary(args,request);
      assert.deepEqual(replay.results,page.results);
    }
    cursor=page.cursor;
    if(!page.has_more)break;
  }while(out.length<=1762);
  assert.deepEqual(out,rows.map(r=>r.doc_id));
  assert.equal(new Set(out).size,1762);
  assert.ok(requests.some(r=>r.distinct_ids.length===20));
});

test('mismatched filters do not consume a cursor and older publish_time does not reorder it',async()=>{
  const rows=[row('new',{rank_date:'2026-10-28 15:00:00',publish_time:'2026-10-27 08:00:00'}),row('old')];
  const {request}=pagingRequest(rows);
  const first=await searchLibrary({meeting_scope:'institution',limit:1},request);
  assert.equal(first.results[0].doc_id,'new');
  await assert.rejects(searchLibrary({meeting_scope:'personal',cursor:first.cursor},request),/FILTER_MISMATCH/);
  const second=await searchLibrary({meeting_scope:'institution',cursor:first.cursor,limit:1},request);
  assert.equal(second.results[0].doc_id,'old');
});

test('query sort safety, scope conflicts and title/company filters',async()=>{
  await assert.rejects(searchLibrary({query:'Tesla',sort:'newest'}),/E_QUERY_SORT/);
  await assert.rejects(searchLibrary({meeting_scope:'institution',document_categories:['personal_meetings']}),/SCOPE_CONFLICT/);
  await assert.rejects(searchLibrary({meeting_scope:'institution',document_categories:['foreign_report']}),/SCOPE_CONFLICT/);
  const {request,requests}=pagingRequest([]);
  await searchLibrary({query:'Tesla',search_in:'title',company_names:['Tesla, Inc.'],first_regions:['北美']},request);
  assert.equal(requests[0].query_type,'1');assert.equal(requests[0].order_by,'comprehensive');
  assert.deepEqual(requests[0].company_name,['Tesla, Inc.']);assert.deepEqual(requests[0].first_region,['北美']);
});

test('raw scope code and personal scope cannot leak unrelated records',async()=>{
  const {request}=pagingRequest([row('inst'),row('personal',{institution_meeting_flag:false,personal_meeting_flag:true})]);
  const x=await searchLibrary({document_codes:['personalMeeting']},request);
  assert.deepEqual(x.results.map(r=>r.doc_id),['personal']);
});

test('source date and hierarchical type checks still work',()=>{
  const filters={codes:['summary'],typeIds:['PARENT'],sourceNames:['Goldman Sachs'],markets:[],dateFrom:'2026-10-28'};
  const r=row('x',{type_id:'CHILD',type_full_id:'PARENT:CHILD',institution_name:['Goldman Sachs']});
  assert.equal(resultMatches(r,filters),true);
  assert.equal(resultMatches({...r,publish_time:'2026-10-27'},filters),false);
  assert.equal(resultMatches({...r,institution_name:['Other']},filters),false);
});

test('bad dates and non-advancing upstream cursors fail visibly',async()=>{
  assert.throws(()=>requireDatePair('2026-02-30','2026-03-01'),/BAD_DATE/);
  assert.throws(()=>requireDatePair('2026-10-01',undefined),/BAD_DATE_RANGE/);
  await assert.rejects(searchLibrary({meeting_scope:'institution'},async()=>({results:[],has_next_page:true,search_after:null})),/UPSTREAM_CURSOR/);
});

test('filters paginate and expose account categories/industry/company dictionaries',async()=>{
  const request=async path=>{
    if(path==='/summary/search/category')return [{key:'institutionMeeting',show:true}];
    if(path.startsWith('/summary/industry/list'))return [{industry_id:'A',industry_name:'机械',child:[{industry_id:'B',industry_name:'机器人'}]}];
    if(path.startsWith('/api/v1/kmpadmin/dic/company/list?keyword='))return [{company_name:'Tesla, Inc.',company_code:'TSLA'}];
    throw new Error(path);
  };
  const one=await listFilters({filter_type:'industries',limit:1},request);
  assert.equal(one.next_offset,1);assert.equal(one.total,2);
  const two=await listFilters({filter_type:'industries',offset:one.next_offset,limit:1},request);
  assert.equal(two.industries[0].industry_name,'机器人');assert.equal(two.next_offset,null);
  assert.equal((await listFilters({filter_type:'upstream_categories'},request)).upstream_categories[0].key,'institutionMeeting');
  assert.equal((await listFilters({filter_type:'companies',query:'Tesla'},request)).companies[0].company_code,'TSLA');
});

test('recording task page mode ignores false cursor-mode has_next_page',async()=>{
  let sent;
  const out=await listRecordingTasks({page:2,limit:5,states:[3]},async(path,options)=>{
    sent=JSON.parse(options.body);
    return {current_page_num:2,total:1879,has_next_page:false,results:[{roadshow_id:'x',transcribe_state:3}]};
  });
  assert.equal(out.has_more,true);assert.equal(out.next_page,3);assert.equal(out.results[0].state_name,'录制失败');
  assert.equal(sent.page_num,2);assert.deepEqual(sent.transcribe_state,[3]);
});

test('task detail encodes IDs and suppresses credentials/signed links',async()=>{
  let path;
  const out=await getRecordingTask({roadshow_id:'a:2/b',wechat_group:'a&b'},async p=>{path=p;return {title:'test',token:'secret',password:'secret',file_url:'https://example.test/?signature=secret'};});
  assert.match(path,/a%3A2%2Fb\?wechatGroup=a%26b$/);assert.equal(out.detail.token,undefined);assert.equal(out.detail.password,undefined);
  assert.equal(out.detail.file_url,'[link omitted]');
});

test('base metadata does not fetch full text and legacy metadata remains additive',async()=>{
  let path;
  const out=await getDocumentInfo({doc_id:'123_inst_1'},async p=>{path=p;return {read:false,document_type_id:'foreign_summary_roadshow'};});
  assert.match(path,/\/summary\/doc\/base\?doc_id=/);assert.equal(out.read,false);
  const r=row('x',{original_text:'text',author_list:['Author'],institution_name:['Source']});
  const meta=documentMetadata(r);assert.equal(meta.type_name,'分析师纪要');assert.equal(meta.publish_date,'2026-10-28');
  assert.deepEqual(meta.authors,['Author']);assert.equal(meta.institution_meeting_flag,true);
  assert.equal(compactSearchResult(r,false).snippet,undefined);
});

test('separate transcript/digest fields and Office attachments stay accessible without audio confusion',async()=>{
  const {selectDocumentText,documentFileCandidates,extensionFor,listAttachments}=await import('./server.mjs');
  const detail={content:'legacy text',original_text:'full transcript',digest:'long summary'};
  assert.equal(selectDocumentText(detail),'legacy text');assert.equal(selectDocumentText(detail,'original_text'),'full transcript');
  assert.equal(selectDocumentText(detail,'digest'),'long summary');
  const files={file_url:'https://x.test/audio.mp3',original_pdf_path:'https://x.test/report.pdf',attachment_path:'https://x.test/model.xlsx'};
  assert.equal(documentFileCandidates(files).length,2);
  assert.equal(extensionFor('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','https://x.test/file',Buffer.from('PK')),'.xlsx');
  const out=await listAttachments({doc_id:'x'},async()=>[{file_path:'https://x.test/model.xlsx',file_name:'model.xlsx'}]);
  assert.equal(out.attachments[0].attachment_index,0);assert.equal(out.attachments[0].downloadable_document,true);
  assert.equal(out.attachments[0].file_path,'[link omitted]');
});

test('image exporter document IDs include institution suffixes but exclude filesystem paths',async()=>{
  const {isValidDocumentId}=await import('./server.mjs');
  for(const id of ['123','290001790954279_inst_134249'])assert.equal(isValidDocumentId(id),true);
  for(const id of ['',null,'../x','x/y','a\\b','a?b','a\n'])assert.equal(isValidDocumentId(id),false);
});

test('watchlist dictionaries resolve search group IDs without mutating groups',async()=>{
  let called;
  const request=async(path,opts)=>{called=path;assert.equal(opts,undefined);return [{id:49987,name:'自选股',code:'TSLA.O'}];};
  const groups=await listFilters({filter_type:'watchlist_groups'},request);
  assert.equal(groups.watchlist_groups[0].id,49987);
  const members=await listFilters({filter_type:'watchlist_stocks',group_id:'49987',query:'TSLA'},request);
  assert.match(called,/groupId=49987$/);assert.equal(members.returned,1);
  await assert.rejects(listFilters({filter_type:'watchlist_stocks'},request),/group_id/);
});

function makeFakeJwt(payload) {
  const header = Buffer.from(JSON.stringify({ alg: 'HS256', typ: 'JWT' })).toString('base64url');
  const body = Buffer.from(JSON.stringify(payload)).toString('base64url');
  return `${header}.${body}.fakesig`;
}

function makeTestHarness(initialNowMs = Date.parse('2026-11-19T02:00:00Z'), cooldownMs = 6 * 3600 * 1000) {
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-multi-account-'));
  const stateFile = path.join(dir, 'alphaengine_accounts_state.json');
  const keychainStore = new Map();
  let currentNowMs = initialNowMs;
  let desktopState = { appRunning: true, candidates: [] };
  const alertsSent = [];
  const keychainCalls = [];

  const keychain = {
    save(userId, bundle) {
      keychainCalls.push({ op: 'save', userId });
      keychainStore.set(String(userId), {
        userId: String(userId),
        token: bundle.token,
        refreshToken: bundle.refreshToken ?? bundle.refresh_token ?? null,
        exp: bundle.exp,
        nickname: bundle.nickname ?? null,
        phoneLast4: bundle.phoneLast4 ?? null,
      });
      return true;
    },
    load(userId) {
      keychainCalls.push({ op: 'load', userId });
      return keychainStore.get(String(userId)) || null;
    },
  };

  const manager = createAccountManager({
    stateFile,
    cooldownMs,
    nowMs: () => currentNowMs,
    readDesktopSnapshot: () => desktopState,
    keychain,
    sendOpsAlert: async (alert) => {
      alertsSent.push(alert);
      return true;
    },
  });

  return {
    dir,
    stateFile,
    keychainStore,
    keychainCalls,
    alertsSent,
    manager,
    setNowMs: (ms) => { currentNowMs = ms; },
    advanceMs: (ms) => { currentNowMs += ms; },
    setDesktop: (next) => { desktopState = next; },
    cleanup: () => rmSync(dir, { recursive: true, force: true }),
  };
}

test('quota error classifier matches explicit structured signals, treats ambiguous permission-or-quota as retry-only, and ignores echoed params', () => {
  assert.equal(classifyUpstreamError(new Error('E_UPSTREAM_API: 无查看权限或额度已达上限')), 'ambiguous_retry');
  assert.equal(isQuotaOrRateLimitError(new Error('E_UPSTREAM_API: 无查看权限或额度已达上限')), false);
  assert.equal(isQuotaOrRateLimitError(new Error('E_UPSTREAM_API: 额度已达上限')), true);
  assert.equal(isQuotaOrRateLimitError(new Error('E_UPSTREAM_HTTP: HTTP 429: {"message":"Too Many Requests"}')), true);
  assert.equal(isQuotaOrRateLimitError(new Error('E_UPSTREAM_API: quota_exceeded')), true);
  assert.equal(isQuotaOrRateLimitError({ message: 'rate_limited', httpStatus: 200 }), true);
  assert.equal(isQuotaOrRateLimitError(new Error('E_BAD_DATE: 429')), false);
  assert.equal(isQuotaOrRateLimitError(new Error('E_UPSTREAM_HTTP: HTTP 401: 登录已过期')), false);
  assert.equal(isQuotaOrRateLimitError(new Error('E_UPSTREAM_API: 数据不存在')), false);

  // Echoed request params containing "quota_exceeded" in HTTP 400 must NOT classify as quota
  assert.equal(
    classifyUpstreamError({
      httpStatus: 400,
      message: 'E_UPSTREAM_HTTP: HTTP 400: {"message":"invalid query","params":{"query":"quota_exceeded"}}',
      upstreamBody: { message: 'invalid query', params: { query: 'quota_exceeded' } },
    }),
    'none',
  );
  // HTTP 200 with top-level status_code: 429 must classify as quota
  assert.equal(
    classifyUpstreamError({
      httpStatus: 429,
      message: 'E_UPSTREAM_HTTP: HTTP 429',
      upstreamBody: { status_code: 429, message: 'slow down' },
    }),
    'quota',
  );
});

test('A search quota exhausted -> switches to B and succeeds; search exhaustion does not affect read quota; no token leakage', async () => {
  const h = makeTestHarness();
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: '研报账号A', mobile: '13800001111', exp: nowSec + 20 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', name: '研报账号B', phone: '13900002222', exp: nowSec + 25 * 86400 });
    const refreshA = 'refresh-secret-a-999';
    const refreshB = 'refresh-secret-b-888';

    // Account B logged in earlier, saved to keychain
    h.setDesktop({
      appRunning: true,
      candidates: [{ userId: 'acc_b', token: tokenB, refreshToken: refreshB, exp: nowSec + 25 * 86400, nickname: '研报账号B', phoneLast4: '2222' }],
    });
    h.manager.syncAccounts();

    // Now Account A is active in the Desktop App
    h.setDesktop({
      appRunning: true,
      candidates: [{ userId: 'acc_a', token: tokenA, refreshToken: refreshA, exp: nowSec + 20 * 86400, nickname: '研报账号A', phoneLast4: '1111' }],
    });
    h.manager.syncAccounts();

    assert.ok(h.keychainStore.has('acc_a'));
    assert.ok(h.keychainStore.has('acc_b'));

    const stdoutChunks = [];
    const stderrChunks = [];
    const origStdout = process.stdout.write.bind(process.stdout);
    const origStderr = process.stderr.write.bind(process.stderr);
    process.stdout.write = (chunk, ...rest) => { stdoutChunks.push(String(chunk)); return origStdout(chunk, ...rest); };
    process.stderr.write = (chunk, ...rest) => { stderrChunks.push(String(chunk)); return origStderr(chunk, ...rest); };

    try {
      const seenTokens = [];
      const searchResult = await h.manager.executeWithFailover('search', async (token) => {
        seenTokens.push(token);
        if (token === tokenA) {
          throw new Error(`E_UPSTREAM_API: 额度已达上限 (leaked=${tokenA})`);
        }
        return { ok: true, results: [{ doc_id: 'doc_1' }] };
      });
      assert.deepEqual(seenTokens, [tokenA, tokenB]);
      assert.equal(searchResult.ok, true);

      // Verify search exhaustion on A does NOT prevent A from serving 'read'
      const readTokens = [];
      const readResult = await h.manager.executeWithFailover('read', async (token) => {
        readTokens.push(token);
        return { doc_id: 'doc_1', content: 'full text' };
      });
      assert.deepEqual(readTokens, [tokenA]);
      assert.equal(readResult.doc_id, 'doc_1');

      const status = await authStatus({}, h.manager);
      assert.equal(status.status, 'ready');
      assert.equal(status.authenticated, true);
      assert.equal(status.active_search_user_id, 'acc_b');
      assert.equal(status.active_read_user_id, 'acc_a');
      assert.equal(status.accounts.length, 2);

      const accAStatus = status.accounts.find((a) => a.user_id === 'acc_a');
      const accBStatus = status.accounts.find((a) => a.user_id === 'acc_b');
      assert.equal(accAStatus.nickname, '研报账号A');
      assert.equal(accAStatus.phone_last4, '1111');
      assert.equal(accAStatus.search_quota.status, 'exhausted');
      assert.equal(accAStatus.search_quota.label, '已用完');
      assert.ok(accAStatus.search_quota.exhausted_at);
      assert.equal(accAStatus.read_quota.status, 'available');
      assert.equal(accAStatus.read_quota.label, '可用');
      assert.equal(accBStatus.nickname, '研报账号B');
      assert.equal(accBStatus.phone_last4, '2222');
      assert.equal(accBStatus.search_quota.status, 'available');

      // Check 0600 file permissions and zero token leakage in state file, status output, and stdio
      const mode = statSync(h.stateFile).mode & 0o777;
      assert.equal(mode, 0o600);
      const diskState = readFileSync(h.stateFile, 'utf8');
      const combinedText = [
        diskState,
        JSON.stringify(status),
        JSON.stringify(searchResult),
        stdoutChunks.join(''),
        stderrChunks.join(''),
      ].join('\n');
      for (const secret of [tokenA, tokenB, refreshA, refreshB]) {
        assert.equal(combinedText.includes(secret), false, 'secret leaked in output or disk state');
      }
    } finally {
      process.stdout.write = origStdout;
      process.stderr.write = origStderr;
    }
  } finally {
    h.cleanup();
  }
});

test('both accounts exhausted returns original quota error; cooled account retries after cooldown and clears mark on success', async () => {
  const h = makeTestHarness(Date.parse('2026-11-19T02:00:00Z'), 6 * 3600 * 1000);
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: '账号A', exp: nowSec + 20 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: '账号B', exp: nowSec + 20 * 86400 });

    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400, nickname: '账号B' }] });
    h.manager.syncAccounts();
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400, nickname: '账号A' }] });
    h.manager.syncAccounts();

    // Both A and B return quota errors -> must throw A's original error
    await assert.rejects(
      h.manager.executeWithFailover('search', async (token) => {
        if (token === tokenA) throw new Error(`E_UPSTREAM_API: 额度已达上限 [orig-A] token=${tokenA}`);
        throw new Error('E_UPSTREAM_HTTP: HTTP 429: {"message":"Too Many Requests"}');
      }),
      (err) => {
        assert.match(err.message, /额度已达上限 \[orig-A\]/);
        assert.equal(err.message.includes(tokenA), false);
        assert.equal(err.message.includes(tokenB), false);
        return true;
      },
    );

    // While both are in 6h cooldown, upstream is NOT called
    let upstreamCalls = 0;
    h.advanceMs(5 * 3600 * 1000);
    await assert.rejects(
      h.manager.executeWithFailover('search', async () => {
        upstreamCalls += 1;
        return { ok: true };
      }),
      /quota_exceeded/,
    );
    assert.equal(upstreamCalls, 0);

    // After 6h cooldown elapses, next request retries App-preferred account A and clears mark on success
    h.advanceMs(1 * 3600 * 1000 + 1000);
    const retriedTokens = [];
    const recovered = await h.manager.executeWithFailover('search', async (token) => {
      retriedTokens.push(token);
      return { ok: true, recovered: true };
    });
    assert.deepEqual(retriedTokens, [tokenA]);
    assert.equal(recovered.recovered, true);

    const statusAfter = await authStatus({}, h.manager);
    const accA = statusAfter.accounts.find((a) => a.user_id === 'acc_a');
    assert.equal(accA.search_quota.status, 'available');
    assert.equal(accA.search_quota.exhausted_at, null);
  } finally {
    h.cleanup();
  }
});

test('expiring account (< 3 days) sends ops alert once per day per account and keychain fallback works when app is closed', async () => {
  const startMs = Date.parse('2026-11-19T02:00:00Z');
  const h = makeTestHarness(startMs);
  try {
    const nowSec = Math.floor(startMs / 1000);
    const tokenExpiring = makeFakeJwt({ user_id: 'acc_exp', mobile: '13812345678', exp: nowSec + 2 * 86400 });
    const tokenFresh = makeFakeJwt({ user_id: 'acc_fresh', nickname: '长期号', exp: nowSec + 20 * 86400 });

    h.setDesktop({
      appRunning: true,
      candidates: [{ userId: 'acc_exp', token: tokenExpiring, exp: nowSec + 2 * 86400, phoneLast4: '5678' }],
    });
    h.manager.syncAccounts();

    h.setDesktop({
      appRunning: true,
      candidates: [{ userId: 'acc_fresh', token: tokenFresh, exp: nowSec + 20 * 86400, nickname: '长期号' }],
    });
    h.manager.syncAccounts();

    // App is now closed -> should still be ready using keychain accounts and trigger alert for acc_exp only
    h.setDesktop({ appRunning: false, candidates: [] });
    const s1 = await authStatus({}, h.manager);
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(s1.status, 'ready');
    assert.equal(s1.authenticated, true);
    assert.equal(s1.accounts.length, 2);
    assert.equal(h.alertsSent.length, 1);
    assert.equal(h.alertsSent[0].code, 'alphaengine_token_expiring');
    assert.equal(h.alertsSent[0].detail, '尾号5678');
    assert.equal(h.alertsSent[0].message, '请在 AlphaEngine App 里登录账号 尾号5678');

    // Second check on the same day must NOT alert again
    await authStatus({}, h.manager);
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(h.alertsSent.length, 1);

    // Next calendar day triggers again once
    h.advanceMs(24 * 3600 * 1000);
    await authStatus({}, h.manager);
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(h.alertsSent.length, 2);
  } finally {
    h.cleanup();
  }
});

test('1) error sanitization runs BEFORE truncation so secrets crossing the 600-char boundary never leak fragments', async () => {
  const secretToken = 'secret-jwt-token-prefix-0123456789-middle-abcdef-tail-xyz987';
  const refreshSecret = 'refresh-secret-crossing-600-char-boundary-0123456789-abcdef-ghijkl';
  const padding = 'x'.repeat(565);
  const payload = {
    message: `${padding}${refreshSecret}`,
    refresh_token: refreshSecret,
    authorization: `Bearer ${secretToken}`,
    nested: { access_token: secretToken },
  };
  const snippet = formatSanitizedErrorSnippet(payload, [secretToken, refreshSecret], 600);
  assert.equal(snippet.length, 600);
  // Not even a 12-char prefix of refreshSecret or secretToken may survive in the truncated error
  assert.equal(snippet.includes(refreshSecret.slice(0, 12)), false);
  assert.equal(snippet.includes(secretToken.slice(0, 12)), false);

  const origFetch = globalThis.fetch;
  globalThis.fetch = async () =>
    new Response(JSON.stringify(payload), {
      status: 500,
      headers: { 'Content-Type': 'application/json' },
    });
  try {
    await assert.rejects(
      fetchWithToken('/summary/search/list/new', { method: 'POST', body: '{}' }, secretToken, [refreshSecret]),
      (err) => {
        assert.equal(err.message.includes(refreshSecret.slice(0, 12)), false);
        assert.equal(err.message.includes(secretToken.slice(0, 12)), false);
        assert.equal(JSON.stringify(err.upstreamBody).includes(refreshSecret.slice(0, 12)), false);
        return true;
      },
    );
  } finally {
    globalThis.fetch = origFetch;
  }
});

test('2) keychain stores only token in base64 (no refresh_token) and skips commands exceeding 4000 bytes with token-free warning', () => {
  const securityCalls = [];
  const warnings = [];
  const store = new Map();
  const kc = createMacOsKeychain({
    service: 'dalton-alphaengine-test',
    logWarning: (msg) => warnings.push(msg),
    runSecurity: (args, input) => {
      if (args[0] === '-i') {
        securityCalls.push({ args, input, bytes: Buffer.byteLength(input, 'utf8') });
        const m = input.match(/add-generic-password -U -a (\S+) -s (\S+) -w (\S+)/);
        assert.ok(m);
        store.set(`${m[2]}:${m[1]}`, m[3]);
        return '';
      }
      if (args[0] === 'find-generic-password') {
        const key = `${args[2]}:${args[4]}`;
        const val = store.get(key);
        if (!val) throw new Error('not found');
        return val;
      }
      throw new Error('unexpected security args');
    },
  });

  const normalToken = makeFakeJwt({ user_id: 'u1', exp: 2000000000 });
  const ok = kc.save('u1', { token: normalToken, refreshToken: 'must-not-save-refresh', exp: 2000000000 });
  assert.equal(ok, true);
  assert.equal(securityCalls.length, 1);
  assert.ok(securityCalls[0].bytes <= 4000);
  const rawStored = store.get('dalton-alphaengine-test:u1');
  const decodedJson = JSON.parse(Buffer.from(rawStored, 'base64').toString('utf8'));
  assert.equal(decodedJson.token, normalToken);
  assert.equal('refresh_token' in decodedJson, false);
  assert.equal(kc.load('u1').token, normalToken);

  // Oversized token (> 4000 bytes security -i command) must NOT be written and must log a token-free warning
  const hugeToken = `eyJhbGciOiJIUzI1NiJ9.${'a'.repeat(3200)}.sig`;
  const skipped = kc.save('u_huge', { token: hugeToken, exp: 2000000000 });
  assert.equal(skipped, false);
  assert.equal(securityCalls.length, 1);
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /exceeds 4000-byte limit/);
  assert.equal(warnings[0].includes(hugeToken.slice(0, 20)), false);
});

test('3) HTTP 200 with body status_code 429 switches & marks; ambiguous permission-or-quota retries once without marking', async () => {
  const h = makeTestHarness();
  const origFetch = globalThis.fetch;
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 20 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: 'B', exp: nowSec + 20 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();

    // Ambiguous "无查看权限或额度已达上限": retries with B, if B fails too returns original error AND marks neither account
    const ambigTokens = [];
    await assert.rejects(
      h.manager.executeWithFailover('read', async (token) => {
        ambigTokens.push(token);
        const msg = token === tokenA ? '无查看权限或额度已达上限 [A]' : '无查看权限或额度已达上限 [B]';
        const err = new Error(`E_UPSTREAM_API: ${msg}`);
        err.httpStatus = 200;
        err.upstreamBody = { success: false, message: msg };
        throw err;
      }),
      /无查看权限或额度已达上限 \[A\]/,
    );
    assert.deepEqual(ambigTokens, [tokenA, tokenB]);
    const stAfterAmbig = await authStatus({}, h.manager);
    assert.equal(stAfterAmbig.accounts.find((a) => a.user_id === 'acc_a').read_quota.status, 'available');
    assert.equal(stAfterAmbig.accounts.find((a) => a.user_id === 'acc_b').read_quota.status, 'available');

    // HTTP 200 with top-level status_code: 429 triggers switch & marks A
    const authHeaders = [];
    globalThis.fetch = async (_url, init) => {
      authHeaders.push(init.headers.Authorization);
      if (init.headers.Authorization === `Bearer ${tokenA}`) {
        return new Response(JSON.stringify({ status_code: 429, message: 'Too Many Requests' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ success: true, data: { results: [] } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };
    const res = await h.manager.executeWithFailover('search', (token, _acc, secrets) =>
      fetchWithToken('/summary/search/list/new', { method: 'POST', body: '{}' }, token, secrets),
    );
    assert.deepEqual(res, { results: [] });
    assert.deepEqual(authHeaders, [`Bearer ${tokenA}`, `Bearer ${tokenB}`]);
    const stAfter429 = await authStatus({}, h.manager);
    assert.equal(stAfter429.accounts.find((a) => a.user_id === 'acc_a').search_quota.status, 'exhausted');
  } finally {
    globalThis.fetch = origFetch;
    h.cleanup();
  }
});

test('4) concurrency orders: late success does not clear newer mark; retry re-checks state marks and 30s expiry', async () => {
  // Order 1: Req1 starts at t=100, Req2 marks A at t=102, Req1 finishes at t=103 -> must NOT clear A's mark
  const h1 = makeTestHarness(100000);
  try {
    const nowSec = Math.floor(100000 / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', exp: nowSec + 86400 });
    h1.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 86400 }] });
    h1.manager.syncAccounts();

    let releaseReq1;
    const req1Gate = new Promise((resolve) => { releaseReq1 = resolve; });
    const req1 = h1.manager.executeWithFailover('search', async () => {
      await req1Gate;
      return { ok: true };
    });

    h1.setNowMs(102000);
    await assert.rejects(
      h1.manager.executeWithFailover('search', async () => {
        throw new Error('E_UPSTREAM_HTTP: HTTP 429');
      }),
      /429/,
    );

    h1.setNowMs(103000);
    releaseReq1();
    await req1;
    const st1 = await authStatus({}, h1.manager);
    assert.equal(st1.accounts.find((a) => a.user_id === 'acc_a').search_quota.status, 'exhausted');
  } finally {
    h1.cleanup();
  }

  // Order 2 & Order 3: while Req1 awaits A, B gets marked exhausted OR B enters 30s expiry window -> retry skips B
  for (const mode of ['concurrent_mark_b', 'b_expires_during_a']) {
    const startMs = 100000;
    const h2 = makeTestHarness(startMs);
    try {
      const startSec = Math.floor(startMs / 1000);
      const tokenA = makeFakeJwt({ user_id: 'acc_a', exp: startSec + 86400 });
      const bExp = mode === 'b_expires_during_a' ? startSec + 40 : startSec + 86400;
      const tokenB = makeFakeJwt({ user_id: 'acc_b', exp: bExp });
      h2.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: bExp }] });
      h2.manager.syncAccounts();
      h2.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: startSec + 86400 }] });
      h2.manager.syncAccounts();

      let releaseA;
      const aGate = new Promise((resolve) => { releaseA = resolve; });
      const called = [];
      const req1 = h2.manager.executeWithFailover('search', async (token) => {
        called.push(token);
        if (token === tokenA) {
          await aGate;
          throw new Error('E_UPSTREAM_HTTP: HTTP 429: A hit 429');
        }
        return { ok: true };
      });

      if (mode === 'concurrent_mark_b') {
        h2.setNowMs(102000);
        // Mark B exhausted concurrently while Req1 is awaiting A
        h2.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: bExp }] });
        await assert.rejects(
          h2.manager.executeWithFailover('search', async () => {
            throw new Error('E_UPSTREAM_HTTP: HTTP 429: B hit 429');
          }),
          /429/,
        );
        h2.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: startSec + 86400 }] });
      } else {
        // Advance clock by 15s -> B has 25s left (<= 30s buffer)
        h2.setNowMs(115000);
      }

      releaseA();
      await assert.rejects(req1, /A hit 429/);
      assert.deepEqual(called, [tokenA]);
    } finally {
      h2.cleanup();
    }
  }
});

test('5) stale renderer token does not overwrite newer keychain token and newer keychain token is preferred', async () => {
  const startMs = Date.parse('2026-11-19T02:00:00Z');
  const h = makeTestHarness(startMs);
  try {
    const nowSec = Math.floor(startMs / 1000);
    const newerToken = makeFakeJwt({ user_id: 'acc_a', nickname: '新窗口', exp: nowSec + 20 * 86400 });
    const olderToken = makeFakeJwt({ user_id: 'acc_a', nickname: '旧窗口', exp: nowSec - 60 });

    // Newer module tab saved to keychain
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: newerToken, exp: nowSec + 20 * 86400, nickname: '新窗口' }] });
    h.manager.syncAccounts();

    // Newer tab closed; ps only shows stale expired renderer for the same user_id
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: olderToken, exp: nowSec - 60, nickname: '旧窗口' }] });
    h.manager.syncAccounts();

    // Keychain must still keep newerToken, and request/authStatus must use newerToken
    assert.equal(h.keychainStore.get('acc_a').token, newerToken);
    const used = [];
    await h.manager.executeWithFailover('search', async (token) => {
      used.push(token);
      return { ok: true };
    });
    assert.deepEqual(used, [newerToken]);
    const st = await authStatus({}, h.manager);
    assert.equal(st.status, 'ready');
    assert.equal(st.authenticated, true);
  } finally {
    h.cleanup();
  }
});

test('6) endpoint quota mapping routes attachments to read quota and warns when unmapped path defaults to search', async () => {
  const warnings = [];
  assert.equal(resolveEndpointQuotaType('/summary/detail/123/true?system=false', (m) => warnings.push(m)), 'read');
  assert.equal(resolveEndpointQuotaType('/summary/private/detail/123', (m) => warnings.push(m)), 'read');
  assert.equal(resolveEndpointQuotaType('/summary/attachment/list/123', (m) => warnings.push(m)), 'read');
  assert.equal(resolveEndpointQuotaType('/summary/doc/base?doc_id=123', (m) => warnings.push(m)), 'read');
  assert.equal(resolveEndpointQuotaType('/summary/search/list/new', (m) => warnings.push(m)), 'search');
  assert.equal(warnings.length, 0);
  assert.equal(resolveEndpointQuotaType('/summary/unknown/new_endpoint?foo=bar', (m) => warnings.push(m)), 'search');
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /unmapped endpoint "\/summary\/unknown\/new_endpoint"/);

  // With single account whose search quota is exhausted, listAttachments & downloadDocument (attachment) still run via read quota
  const h = makeTestHarness();
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', exp: nowSec + 20 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();

    await assert.rejects(
      h.manager.executeWithFailover('search', async () => { throw new Error('E_UPSTREAM_HTTP: HTTP 429'); }),
      /429/,
    );

    const requestViaManager = (apiPath, opts = {}) =>
      h.manager.executeWithFailover(
        opts.quotaType || resolveEndpointQuotaType(apiPath, (m) => warnings.push(m)),
        async () => [{ file_path: 'https://example.test/att.pdf', file_name: 'att.pdf' }],
      );
    const attOut = await listAttachments({ doc_id: 'doc_1' }, requestViaManager);
    assert.equal(attOut.returned, 1);
    assert.equal(attOut.attachments[0].downloadable_document, true);

    // downloadDocument with invalid attachment index fails cleanly AFTER fetching attachment list via read quota
    await assert.rejects(downloadDocument({ doc_id: 'doc_1', attachment_index: 5 }, requestViaManager), /E_BAD_ATTACHMENT/);
  } finally {
    h.cleanup();
  }
});

test('7) unwritable state file logs warning without token and continues serving valid desktop/keychain tokens', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-unwritable-state-'));
  const blockingFile = path.join(dir, 'not-a-dir');
  writeFileSync(blockingFile, 'blocker', 'utf8');
  const unwritableStateFile = path.join(blockingFile, 'alphaengine_accounts_state.json');
  const warnings = [];
  const kcMap = new Map();
  const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
  const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: '正常号', exp: nowSec + 20 * 86400 });

  const mgr = createAccountManager({
    stateFile: unwritableStateFile,
    nowMs: () => Date.parse('2026-11-19T02:00:00Z'),
    readDesktopSnapshot: () => ({
      appRunning: true,
      candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400, nickname: '正常号' }],
    }),
    keychain: {
      save: (uid, b) => { kcMap.set(uid, b); return true; },
      load: (uid) => kcMap.get(uid) || null,
    },
    logWarning: (msg) => warnings.push(msg),
  });

  try {
    const res = await mgr.executeWithFailover('search', async (tok) => ({ tokUsed: tok === tokenA }));
    assert.equal(res.tokUsed, true);
    const st = await authStatus({}, mgr);
    assert.equal(st.status, 'ready');
    assert.equal(st.authenticated, true);
    assert.ok(warnings.length >= 1);
    assert.equal(warnings.join('\n').includes(tokenA), false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('8) partial delivery is marked as alerted and concurrent managers share daily lock file without duplicate alerts', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-cross-proc-alert-'));
  const stateFile = path.join(dir, 'alphaengine_accounts_state.json');
  const nowMs = Date.parse('2026-11-19T02:00:00Z');
  const nowSec = Math.floor(nowMs / 1000);
  const expToken = makeFakeJwt({ user_id: 'acc_exp', nickname: '到期号', exp: nowSec + 86400 });

  // Simulate two independent processes sharing the same stateFile/markerDir
  let sendCount = 0;
  const makeMgr = () =>
    createAccountManager({
      stateFile,
      nowMs: () => nowMs,
      readDesktopSnapshot: () => ({
        appRunning: true,
        candidates: [{ userId: 'acc_exp', token: expToken, exp: nowSec + 86400, nickname: '到期号' }],
      }),
      keychain: { save: () => true, load: () => null },
      sendOpsAlert: async () => {
        sendCount += 1;
        await new Promise((r) => setTimeout(r, 20));
        return true;
      },
    });

  try {
    const m1 = makeMgr();
    const m2 = makeMgr();
    await Promise.all([m1.checkExpiringAccountsAndAlert(), m2.checkExpiringAccountsAndAlert()]);
    assert.equal(sendCount, 1);

    // Verify sendDefaultOpsAlert behavior against HTTP 502 partial delivery (any_succeeded / results ok:true)
    const envFile = path.join(dir, 'gw.env');
    writeFileSync(envFile, 'INTERNAL_SERVICE_TOKEN=test-gw-token\n', 'utf8');
    const origFetch = globalThis.fetch;
    let gwCalls = 0;
    globalThis.fetch = async () => {
      gwCalls += 1;
      return new Response(
        JSON.stringify({
          ok: false,
          any_succeeded: true,
          results: [
            { target: 'feishu:user:a', ok: true, message_id: 'om_1' },
            { target: 'feishu:user:b', ok: false, error: 'Error' },
          ],
        }),
        { status: 502, headers: { 'Content-Type': 'application/json' } },
      );
    };
    try {
      const mPartial = createAccountManager({
        stateFile: path.join(dir, 'partial_state.json'),
        nowMs: () => nowMs,
        readDesktopSnapshot: () => ({
          appRunning: true,
          candidates: [{ userId: 'acc_exp2', token: expToken, exp: nowSec + 86400, nickname: '部分成功号' }],
        }),
        keychain: { save: () => true, load: () => null },
        sendOpsAlert: ({ code, detail }) =>
          sendDefaultOpsAlert({ code, detail, envFile, gatewayUrl: 'http://127.0.0.1:8962/internal/ops-alerts' }),
      });
      await mPartial.checkExpiringAccountsAndAlert();
      await mPartial.checkExpiringAccountsAndAlert();
      assert.equal(gwCalls, 1);
    } finally {
      globalThis.fetch = origFetch;
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('GLM-1 & GLM-2) security timeout (5s) warns without blocking, account whitelist rejects unsafe user_id, and quoteSecurityInteractiveArg handles quotes/backslashes/newlines', () => {
  assert.equal(quoteSecurityInteractiveArg('123456'), '123456');
  assert.equal(quoteSecurityInteractiveArg('acc_a-1:test@x.y'), 'acc_a-1:test@x.y');
  assert.equal(quoteSecurityInteractiveArg('has space'), '"has space"');
  assert.equal(quoteSecurityInteractiveArg('a"b\\c'), '"a\\"b\\\\c"');
  assert.throws(() => quoteSecurityInteractiveArg('bad\nline'), /E_KEYCHAIN_INVALID_ARG/);
  assert.throws(() => quoteSecurityInteractiveArg('bad\rline'), /E_KEYCHAIN_INVALID_ARG/);
  assert.throws(() => quoteSecurityInteractiveArg('bad\0nul'), /E_KEYCHAIN_INVALID_ARG/);

  assert.equal(isValidKeychainAccount('123456789'), true);
  assert.equal(isValidKeychainAccount('acc_a-1:test@x.y'), true);
  assert.equal(isValidKeychainAccount(''), false);
  assert.equal(isValidKeychainAccount('bad user'), false);
  assert.equal(isValidKeychainAccount('bad"quote'), false);
  assert.equal(isValidKeychainAccount('bad\\slash'), false);
  assert.equal(isValidKeychainAccount('bad\nline'), false);
  assert.equal(isValidKeychainAccount('x'.repeat(129)), false);

  const warnings = [];
  const seenTimeouts = [];
  let securityInvoked = 0;
  const kc = createMacOsKeychain({
    service: 'dalton-alphaengine-test',
    timeoutMs: 5000,
    logWarning: (m) => warnings.push(m),
    runSecurity: (_args, _input, timeout) => {
      securityInvoked += 1;
      seenTimeouts.push(timeout);
      throw Object.assign(new Error('ETIMEDOUT'), { code: 'ETIMEDOUT', killed: true, signal: 'SIGTERM' });
    },
  });

  const tok = makeFakeJwt({ user_id: '12345', exp: 2000000000 });
  // Unsafe account ID must NOT call security CLI
  assert.equal(kc.save('bad"account', { token: tok, exp: 2000000000 }), false);
  assert.equal(kc.load('bad\naccount'), null);
  assert.equal(securityInvoked, 0);

  // Timeout on save and load degrades cleanly with token-free warnings and passes 5000ms timeout
  assert.equal(kc.save('12345', { token: tok, exp: 2000000000 }), false);
  assert.equal(kc.load('12345'), null);
  assert.deepEqual(seenTimeouts, [5000, 5000]);
  assert.ok(warnings.some((w) => w.includes('timeout') && !w.includes(tok)));
  assert.ok(warnings.some((w) => w.includes('timed out') && !w.includes(tok)));
});

test('GLM-3 & GLM-4) authStatus does not block on slow alerts, and accounts expired > 7 days stop daily reminders', async () => {
  const startMs = Date.parse('2026-11-19T02:00:00Z');
  const h = makeTestHarness(startMs);
  try {
    const nowSec = Math.floor(startMs / 1000);
    const oldExpiredToken = makeFakeJwt({ user_id: 'acc_old_exp', nickname: '废弃号', exp: nowSec - 8 * 86400 });
    const soonExpiringToken = makeFakeJwt({ user_id: 'acc_soon', nickname: '临期号', exp: nowSec + 2 * 86400 });

    h.setDesktop({
      appRunning: true,
      candidates: [
        { userId: 'acc_old_exp', token: oldExpiredToken, exp: nowSec - 8 * 86400, nickname: '废弃号' },
        { userId: 'acc_soon', token: soonExpiringToken, exp: nowSec + 2 * 86400, nickname: '临期号' },
      ],
    });
    h.manager.syncAccounts();

    // Slow alert sender (60ms) must NOT block authStatus()
    let releaseAlert;
    const slowMgr = createAccountManager({
      stateFile: h.stateFile,
      nowMs: () => startMs,
      readDesktopSnapshot: () => ({
        appRunning: true,
        candidates: [
          { userId: 'acc_old_exp', token: oldExpiredToken, exp: nowSec - 8 * 86400, nickname: '废弃号' },
          { userId: 'acc_soon', token: soonExpiringToken, exp: nowSec + 2 * 86400, nickname: '临期号' },
        ],
      }),
      keychain: { save: () => true, load: () => null },
      sendOpsAlert: async (alert) => {
        h.alertsSent.push(alert);
        await new Promise((r) => { releaseAlert = r; setTimeout(r, 60); });
        return true;
      },
    });

    const t0 = Date.now();
    const st = await authStatus({}, slowMgr);
    const elapsed = Date.now() - t0;
    assert.ok(elapsed < 40, `authStatus blocked for ${elapsed}ms`);
    assert.equal(st.accounts.find((a) => a.user_id === 'acc_old_exp').token_expired, true);

    await new Promise((r) => setTimeout(r, 80));
    if (releaseAlert) releaseAlert();
    // Only acc_soon should be alerted; acc_old_exp (> 7 days expired) must NOT alert
    assert.equal(h.alertsSent.length, 1);
    assert.equal(h.alertsSent[0].userId, 'acc_soon');
  } finally {
    h.cleanup();
  }
});

test('GLM-6) classifyUpstreamError upstreamBody/httpStatus branches, single-account compatibility, and corrupt state file degradation', async () => {
  // upstreamBody / httpStatus branches
  assert.equal(classifyUpstreamError({ httpStatus: 429, upstreamBody: { message: 'any' } }), 'quota');
  assert.equal(classifyUpstreamError({ httpStatus: 200, upstreamBody: { status_code: 429 } }), 'quota');
  assert.equal(classifyUpstreamError({ httpStatus: 400, upstreamBody: { status: 'quota_exceeded' } }), 'quota');
  assert.equal(classifyUpstreamError({ httpStatus: 400, upstreamBody: { error_code: 'rate_limited' } }), 'quota');
  assert.equal(classifyUpstreamError({ httpStatus: 200, upstreamBody: { code: 'quota_exceeded' } }), 'quota');
  assert.equal(classifyUpstreamError({ httpStatus: 200, upstreamBody: { error: { status_code: 429 } } }), 'quota');
  assert.equal(classifyUpstreamError({ httpStatus: 200, upstreamBody: { error: { error_code: 'rate_limited' } } }), 'quota');
  assert.equal(classifyUpstreamError({ httpStatus: 200, upstreamBody: { error: { message: '额度不足' } } }), 'quota');
  assert.equal(classifyUpstreamError({ httpStatus: 200, upstreamBody: { message: '无查看权限或额度已达上限' } }), 'ambiguous_retry');
  assert.equal(classifyUpstreamError({ httpStatus: 400, upstreamBody: { error_code: 'E_BAD_ARGS', message: 'quota_exceeded' } }), 'none');

  // Single-account compatibility + corrupt state file degradation
  const startMs = Date.parse('2026-11-19T02:00:00Z');
  const h = makeTestHarness(startMs, 6 * 3600 * 1000);
  try {
    // 1. Corrupt state file on disk
    writeFileSync(h.stateFile, '{corrupt json!!!', 'utf8');

    // No app running and no keychain -> app_not_running
    h.setDesktop({ appRunning: false, candidates: [] });
    const stEmpty = await authStatus({}, h.manager);
    assert.equal(stEmpty.status, 'app_not_running');
    assert.equal(stEmpty.authenticated, false);

    // App running without module page -> no_module_page
    h.setDesktop({ appRunning: true, candidates: [] });
    const stNoPage = await authStatus({}, h.manager);
    assert.equal(stNoPage.status, 'no_module_page');

    // Single valid account in App -> works despite earlier corrupt state file
    const nowSec = Math.floor(startMs / 1000);
    const tokenSingle = makeFakeJwt({ user_id: '998877', nickname: '单账号', exp: nowSec + 20 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: '998877', token: tokenSingle, exp: nowSec + 20 * 86400, nickname: '单账号' }] });

    const okRes = await h.manager.executeWithFailover('search', async (tok) => ({ ok: tok === tokenSingle }));
    assert.equal(okRes.ok, true);

    // Quota exhaustion on single account marks it and rethrows original error
    await assert.rejects(
      h.manager.executeWithFailover('search', async () => {
        const err = new Error('E_UPSTREAM_HTTP: HTTP 429: single-limit');
        err.httpStatus = 429;
        err.upstreamBody = { status_code: 429, message: 'single-limit' };
        throw err;
      }),
      /single-limit/,
    );
    const stExhausted = await authStatus({}, h.manager);
    assert.equal(stExhausted.accounts.length, 1);
    assert.equal(stExhausted.accounts[0].search_quota.status, 'exhausted');
    assert.equal(stExhausted.accounts[0].read_quota.status, 'available');

    // State file was overwritten with valid JSON
    const parsedDisk = JSON.parse(readFileSync(h.stateFile, 'utf8'));
    assert.equal(parsedDisk.accounts['998877'].quota.search.exhausted_at !== null, true);
  } finally {
    h.cleanup();
  }
});

test('R4-1) concurrent state writes merge per-account/per-quota without overwriting another process cooldown', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-r4-merge-'));
  const stateFile = path.join(dir, 'alphaengine_accounts_state.json');
  const nowMs = Date.parse('2026-11-19T02:00:00Z');
  const nowSec = Math.floor(nowMs / 1000);
  const tokenA = makeFakeJwt({ user_id: '1001', nickname: '号A', exp: nowSec + 20 * 86400 });
  const tokenB = makeFakeJwt({ user_id: '1002', nickname: '号B', exp: nowSec + 20 * 86400 });
  const kc = new Map([
    ['1001', { userId: '1001', token: tokenA, exp: nowSec + 20 * 86400 }],
    ['1002', { userId: '1002', token: tokenB, exp: nowSec + 20 * 86400 }],
  ]);

  let m2;
  let injectedDuringKeychainLoad = false;
  // Process 1 reads state, then pauses inside keychain.load while Process 2 writes a 429 cooldown for 1001.search
  const m1 = createAccountManager({
    stateFile,
    nowMs: () => nowMs + 5000,
    readDesktopSnapshot: () => ({
      appRunning: true,
      candidates: [{ userId: '1002', token: tokenB, exp: nowSec + 20 * 86400, nickname: '号B' }],
    }),
    keychain: {
      save: () => true,
      load: (uid) => {
        if (!injectedDuringKeychainLoad && uid === '1002') {
          injectedDuringKeychainLoad = true;
          // Process 2 marks 1001 search quota exhausted on disk while Process 1 is mid-sync
          m2.executeWithFailover('search', async () => {
            const err = new Error('E_UPSTREAM_HTTP: HTTP 429');
            err.httpStatus = 429;
            err.upstreamBody = { status_code: 429 };
            throw err;
          }).catch(() => {});
        }
        return kc.get(uid) || null;
      },
    },
  });

  m2 = createAccountManager({
    stateFile,
    nowMs: () => nowMs + 2000,
    readDesktopSnapshot: () => ({
      appRunning: true,
      candidates: [{ userId: '1001', token: tokenA, exp: nowSec + 20 * 86400, nickname: '号A' }],
    }),
    keychain: { save: () => true, load: (uid) => kc.get(uid) || null },
  });

  try {
    // Seed both accounts on disk first
    m2.syncAccounts();
    // Process 1 runs syncAccounts(); mid-way Process 2 writes 1001.search exhaustion to disk
    m1.syncAccounts();
    // Wait a tick for m2's async rejection handler if needed
    await new Promise((r) => setTimeout(r, 10));

    // Process 1's save MUST NOT erase Process 2's 1001.search exhaustion mark
    const finalDisk = JSON.parse(readFileSync(stateFile, 'utf8'));
    assert.ok(finalDisk.accounts['1001'].quota.search.exhausted_at, '1001 search exhaustion was overwritten');
    assert.equal(finalDisk.accounts['1001'].quota.read.exhausted_at, null);
    assert.ok(finalDisk.accounts['1002'].updated_at);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('R4-2) searchLibrary switches account on HTTP 200 with {"error":{"status_code":429}} instead of returning empty results', async () => {
  const h = makeTestHarness();
  const origFetch = globalThis.fetch;
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 20 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: 'B', exp: nowSec + 20 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();

    const authHeaders = [];
    globalThis.fetch = async (url, init) => {
      authHeaders.push({ url: String(url), auth: init.headers.Authorization });
      if (init.headers.Authorization === `Bearer ${tokenA}`) {
        return new Response(JSON.stringify({ error: { status_code: 429, message: 'nested rate limit' } }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(
        JSON.stringify({
          success: true,
          data: {
            results: [{ doc_id: 'doc_from_b', title: 'NVDA Earnings', publish_time: '2026-11-18 10:00:00', code: 'summary' }],
            total: 1,
            has_next_page: false,
          },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    };

    const res = await searchLibrary({ query: 'NVDA' }, (apiPath, opts) => apiRequest(apiPath, opts, h.manager));
    assert.equal(res.returned, 1);
    assert.equal(res.results[0].doc_id, 'doc_from_b');
    assert.deepEqual(
      authHeaders.map((x) => x.auth),
      [`Bearer ${tokenA}`, `Bearer ${tokenB}`],
    );

    const st = await authStatus({}, h.manager);
    assert.equal(st.accounts.find((a) => a.user_id === 'acc_a').search_quota.status, 'exhausted');
  } finally {
    globalThis.fetch = origFetch;
    h.cleanup();
  }
});

test('R4-3) readable-only state file keeps in-memory cooldown so second search skips exhausted account directly', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-r4-readonly-'));
  const stateFile = path.join(dir, 'alphaengine_accounts_state.json');
  const nowMs = Date.parse('2026-11-19T02:00:00Z');
  const nowSec = Math.floor(nowMs / 1000);
  const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 20 * 86400 });
  const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: 'B', exp: nowSec + 20 * 86400 });
  const kc = new Map([
    ['acc_a', { userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }],
    ['acc_b', { userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400 }],
  ]);
  const warnings = [];
  const mgr = createAccountManager({
    stateFile,
    nowMs: () => nowMs,
    readDesktopSnapshot: () => ({
      appRunning: true,
      candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400, nickname: 'A' }],
    }),
    keychain: { save: () => true, load: (uid) => kc.get(uid) || null },
    logWarning: (m) => warnings.push(m),
  });

  try {
    // Seed state file with both accounts writable first, then lock file + directory read-only
    writeFileSync(
      stateFile,
      JSON.stringify({
        version: 1,
        last_used_user_id: null,
        accounts: {
          acc_a: { user_id: 'acc_a', exp: nowSec + 20 * 86400, quota: { search: { exhausted_at: null }, read: { exhausted_at: null } } },
          acc_b: { user_id: 'acc_b', exp: nowSec + 20 * 86400, quota: { search: { exhausted_at: null }, read: { exhausted_at: null } } },
        },
      }),
      { mode: 0o600 },
    );
    chmodSync(stateFile, 0o444);
    chmodSync(dir, 0o555);

    const req1Tokens = [];
    const r1 = await mgr.executeWithFailover('search', async (tok) => {
      req1Tokens.push(tok);
      if (tok === tokenA) {
        const err = new Error('E_UPSTREAM_HTTP: HTTP 429');
        err.httpStatus = 429;
        err.upstreamBody = { status_code: 429 };
        throw err;
      }
      return { ok: true, run: 1 };
    });
    assert.equal(r1.ok, true);
    assert.deepEqual(req1Tokens, [tokenA, tokenB]);

    // Second search reads the still-stale read-only disk file, merges memoryState, and goes directly to B!
    const req2Tokens = [];
    const r2 = await mgr.executeWithFailover('search', async (tok) => {
      req2Tokens.push(tok);
      return { ok: true, run: 2 };
    });
    assert.equal(r2.ok, true);
    assert.deepEqual(req2Tokens, [tokenB]);
    assert.ok(warnings.some((w) => w.includes('failed to persist account state')));
  } finally {
    try { chmodSync(dir, 0o755); } catch {}
    try { chmodSync(stateFile, 0o644); } catch {}
    rmSync(dir, { recursive: true, force: true });
  }
});

test('R4-4) getRecordingStatus runs counts and preview on the same account and fails over the whole pair on 429', async () => {
  const h = makeTestHarness();
  const origFetch = globalThis.fetch;
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 20 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: 'B', exp: nowSec + 20 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();

    const calls = [];
    globalThis.fetch = async (url, init) => {
      const u = String(url);
      const auth = init.headers.Authorization;
      calls.push({ url: u, auth });
      if (auth === `Bearer ${tokenA}` && u.includes('/booked/preview')) {
        return new Response(JSON.stringify({ status_code: 429, message: 'Too Many Requests' }), {
          status: 429,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      const tag = auth === `Bearer ${tokenA}` ? 'A' : 'B';
      if (u.includes('/booked/count/list')) {
        return new Response(JSON.stringify({ success: true, data: { source_account: tag, total: 3 } }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ success: true, data: { source_account: tag, items: [] } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const statusRes = await getRecordingStatus({ meeting_scope: 'personal' }, apiRequest, h.manager);
    // Both counts and preview must come from account B (never mixed A+B)
    assert.equal(statusRes.counts.source_account, 'B');
    assert.equal(statusRes.preview.source_account, 'B');
    assert.equal(calls.filter((c) => c.auth === `Bearer ${tokenA}`).length, 2);
    assert.equal(calls.filter((c) => c.auth === `Bearer ${tokenB}`).length, 2);
  } finally {
    globalThis.fetch = origFetch;
    h.cleanup();
  }
});

test('R5-1) getRecordingStatus fails over as soon as one request hits quota, even while the other is still pending', async () => {
  const h = makeTestHarness();
  const hanging = [];
  const origFetch = globalThis.fetch;
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 20 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: 'B', exp: nowSec + 20 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();

    globalThis.fetch = async (url, init) => {
      const u = String(url);
      const auth = init.headers.Authorization;
      if (auth === `Bearer ${tokenA}`) {
        if (u.includes('/booked/preview')) {
          return new Response(JSON.stringify({ status_code: 429, message: 'Too Many Requests' }), {
            status: 429,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        // Account A's count request stays pending until the test releases it.
        return new Promise((_resolve, reject) => {
          hanging.push(() => reject(new Error('released')));
        });
      }
      const body = u.includes('/booked/count/list') ? { source_account: 'B', total: 1 } : { source_account: 'B', items: [] };
      return new Response(JSON.stringify({ success: true, data: body }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const started = Date.now();
    const statusRes = await getRecordingStatus({ meeting_scope: 'personal' }, apiRequest, h.manager);
    assert.ok(Date.now() - started < 5000, 'failover must not wait for the hanging request');
    assert.equal(statusRes.counts.source_account, 'B');
    assert.equal(statusRes.preview.source_account, 'B');
  } finally {
    for (const release of hanging) release();
    globalThis.fetch = origFetch;
    h.cleanup();
  }
});

test('R4-5) gateway alert timeout keeps daily marker (no duplicate alert); definitive failure deletes marker to allow retry', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-r4-alert-timeout-'));
  const nowMs = Date.parse('2026-11-19T02:00:00Z');
  const nowSec = Math.floor(nowMs / 1000);
  const expToken = makeFakeJwt({ user_id: '5001', nickname: '超时号', exp: nowSec + 86400 });
  const envFile = path.join(dir, 'gw.env');
  writeFileSync(envFile, 'INTERNAL_SERVICE_TOKEN=tok-123\n', 'utf8');
  const origFetch = globalThis.fetch;

  try {
    // 1. Timeout -> outcome: 'uncertain' -> marker kept -> second check does NOT re-send
    const stateTimeout = path.join(dir, 'timeout', 'state.json');
    let timeoutFetches = 0;
    globalThis.fetch = async () => {
      timeoutFetches += 1;
      throw Object.assign(new Error('The operation was aborted due to timeout'), { name: 'TimeoutError' });
    };
    const mTimeout = createAccountManager({
      stateFile: stateTimeout,
      nowMs: () => nowMs,
      readDesktopSnapshot: () => ({
        appRunning: true,
        candidates: [{ userId: '5001', token: expToken, exp: nowSec + 86400, nickname: '超时号' }],
      }),
      keychain: { save: () => true, load: () => null },
      sendOpsAlert: ({ code, detail }) =>
        sendDefaultOpsAlert({ code, detail, envFile, gatewayUrl: 'http://127.0.0.1:8962/internal/ops-alerts' }),
    });
    await mTimeout.checkExpiringAccountsAndAlert();
    await mTimeout.checkExpiringAccountsAndAlert();
    assert.equal(timeoutFetches, 1);
    const markerFile = path.join(path.dirname(stateTimeout), 'alphaengine_alert_markers', '5001_2026-11-19.lock');
    assert.equal(existsSync(markerFile), true);

    // 2. Definitive complete failure (502 any_succeeded: false) -> marker deleted -> next check retries and succeeds
    const stateFail = path.join(dir, 'fail', 'state.json');
    let failAttempt = 0;
    globalThis.fetch = async () => {
      failAttempt += 1;
      if (failAttempt === 1) {
        return new Response(
          JSON.stringify({ ok: false, any_succeeded: false, results: [{ target: 'a', ok: false }] }),
          { status: 502, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({ ok: true, any_succeeded: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };
    const mFail = createAccountManager({
      stateFile: stateFail,
      nowMs: () => nowMs,
      readDesktopSnapshot: () => ({
        appRunning: true,
        candidates: [{ userId: '5001', token: expToken, exp: nowSec + 86400, nickname: '失败重试号' }],
      }),
      keychain: { save: () => true, load: () => null },
      sendOpsAlert: ({ code, detail }) =>
        sendDefaultOpsAlert({ code, detail, envFile, gatewayUrl: 'http://127.0.0.1:8962/internal/ops-alerts' }),
    });
    const first = await mFail.checkExpiringAccountsAndAlert();
    assert.equal(first.length, 0);
    const failMarker = path.join(path.dirname(stateFail), 'alphaengine_alert_markers', '5001_2026-11-19.lock');
    assert.equal(existsSync(failMarker), false);

    const second = await mFail.checkExpiringAccountsAndAlert();
    assert.equal(second.length, 1);
    assert.equal(failAttempt, 2);
  } finally {
    globalThis.fetch = origFetch;
    rmSync(dir, { recursive: true, force: true });
  }
});

test('R8-1) a malformed field in an error body is skipped, not allowed to hide the quota signal', () => {
  assert.equal(
    classifyUpstreamError({ httpStatus: 200, upstreamBody: { message: '额度不足', error_code: { toString: null } } }),
    'quota',
  );
  assert.equal(classifyUpstreamError({ httpStatus: { toString: null }, upstreamBody: { status_code: { valueOf: null } } }), 'none');
});

test('R9-1) a 200 body with an object status_code and a quota message still switches accounts through the request path', async () => {
  const h = makeTestHarness();
  const origFetch = globalThis.fetch;
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 20 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: 'B', exp: nowSec + 20 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();

    globalThis.fetch = async (url, init) => {
      const u = String(url);
      if (init.headers.Authorization === `Bearer ${tokenA}`) {
        return new Response(JSON.stringify({ status_code: { toString: null }, message: '额度不足' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      const body = u.includes('/booked/count/list') ? { source_account: 'B', total: 1 } : { source_account: 'B', items: [] };
      return new Response(JSON.stringify({ success: true, data: body }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const statusRes = await getRecordingStatus({ meeting_scope: 'personal' }, apiRequest, h.manager);
    assert.equal(statusRes.counts.source_account, 'B');
    assert.equal(statusRes.preview.source_account, 'B');
  } finally {
    globalThis.fetch = origFetch;
    h.cleanup();
  }
});

test('R10-1) through the request path, a body status_code of "0" keeps the HTTP 429, so the request switches accounts', async () => {
  const h = makeTestHarness();
  const origFetch = globalThis.fetch;
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 20 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: 'B', exp: nowSec + 20 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();

    globalThis.fetch = async (url, init) => {
      const u = String(url);
      if (init.headers.Authorization === `Bearer ${tokenA}`) {
        return new Response(JSON.stringify({ status_code: '0', error: { status_code: 403 } }), {
          status: 429,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      const body = u.includes('/booked/count/list') ? { source_account: 'B', total: 1 } : { source_account: 'B', items: [] };
      return new Response(JSON.stringify({ success: true, data: body }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const statusRes = await getRecordingStatus({ meeting_scope: 'personal' }, apiRequest, h.manager);
    assert.equal(statusRes.counts.source_account, 'B');
    assert.equal(statusRes.preview.source_account, 'B');
  } finally {
    globalThis.fetch = origFetch;
    h.cleanup();
  }
});

test('book_institution_meeting content formatting: timezone conversion, cross-year, with/without note, invalid inputs', () => {
  const now2026 = () => Date.parse('2026-12-04T02:00:00Z'); // 2026-12-04 10:00 Beijing

  // 1. Naive ISO time defaults to Asia/Shanghai, same year omits year, no note -> 3 lines
  const naive = formatInstitutionMeetingContent(
    {
      start_time: '2026-12-05T10:00:00',
      topic: 'Trainium 近况调研',
      link: 'https://meeting.example.com/dm/room1',
    },
    { nowMs: now2026 },
  );
  assert.equal(naive.content, '12 月 5 日 10:00\nTrainium 近况调研\nhttps://meeting.example.com/dm/room1');
  assert.equal(naive.parsedTime.beijingDate, '2026-12-05');
  assert.equal(naive.parsedTime.beijingDateTime, '2026-12-05 10:00');
  assert.equal(naive.linkDomain, 'meeting.example.com');

  // 2. Explicit timezone (UTC & US Eastern crossing day boundary) converts to Beijing time
  const fromUtc = formatInstitutionMeetingContent(
    {
      start_time: '2026-12-05T02:00:00Z',
      topic: 'Trainium 近况调研',
      link: 'https://meeting.example.com/dm/room1',
    },
    { nowMs: now2026 },
  );
  assert.equal(fromUtc.content, naive.content);

  const fromEst = formatInstitutionMeetingContent(
    {
      start_time: '2026-12-04T21:00:00-05:00',
      topic: 'Trainium 近况调研',
      link: 'https://meeting.example.com/dm/room1',
      note: '入会密码 889900',
    },
    { nowMs: now2026 },
  );
  assert.equal(
    fromEst.content,
    '12 月 5 日 10:00\nTrainium 近况调研\nhttps://meeting.example.com/dm/room1\n入会密码 889900',
  );

  // 3. Cross-year date (including UTC Dec 31 converting to Beijing Jan 1 next year) & Beijing 00:00 midnight
  const crossYear = formatInstitutionMeetingContent(
    {
      start_time: '2026-12-31T18:30:00Z',
      topic: '新年展望电话会',
      link: 'https://zoom.example.com/j/123456',
      note: '英文会议',
    },
    { nowMs: now2026 },
  );
  assert.equal(
    crossYear.content,
    '2027 年 1 月 1 日 02:30\n新年展望电话会\nhttps://zoom.example.com/j/123456\n英文会议',
  );
  assert.equal(crossYear.parsedTime.beijingDate, '2027-01-01');

  const midnight = formatInstitutionMeetingContent(
    {
      start_time: '2026-12-05T16:00:00Z', // 2026-12-06 00:00 Beijing
      topic: '午夜电话会',
      link: 'https://meeting.example.com/dm/mid',
    },
    { nowMs: now2026 },
  );
  assert.equal(midnight.content, '12 月 6 日 00:00\n午夜电话会\nhttps://meeting.example.com/dm/mid');
  assert.equal(midnight.parsedTime.beijingDate, '2026-12-06');
  assert.equal(midnight.parsedTime.beijingDateTime, '2026-12-06 00:00');

  // 4. Invalid dates and links fail clearly
  assert.throws(
    () =>
      formatInstitutionMeetingContent(
        { start_time: '2026-02-30T10:00:00', topic: 'Bad Date', link: 'https://meeting.example.com/a' },
        { nowMs: now2026 },
      ),
    /E_BAD_START_TIME/,
  );
  assert.throws(
    () =>
      formatInstitutionMeetingContent(
        { start_time: '2026-12-05T10:00:00', topic: 'Bad Link', link: 'not-a-url' },
        { nowMs: now2026 },
      ),
    /E_BAD_LINK/,
  );
});

test('book_institution_meeting errors clearly when institution chat ID is unconfigured and sends no request', async () => {
  let calls = 0;
  const stubRequest = async () => {
    calls += 1;
    return { code: 200, success: true };
  };
  await assert.rejects(
    bookInstitutionMeeting(
      {
        start_time: '2026-12-05T10:00:00',
        topic: 'Trainium 近况调研',
        link: 'https://meeting.example.com/dm/room1',
      },
      stubRequest,
      { env: {}, envFiles: [], dedupCache: new Map() },
    ),
    /未配置机构会话标识/,
  );
  assert.equal(calls, 0);

  // Verify env file fallback resolves ALPHAENGINE_INSTITUTION_CHAT_ID
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-booking-env-'));
  try {
    const envPath = path.join(dir, 'alphaengine.env');
    writeFileSync(envPath, '# comment\nALPHAENGINE_INSTITUTION_CHAT_ID="example@chatroom"\n', 'utf8');
    assert.equal(resolveInstitutionChatId({ env: {}, envFiles: [envPath] }), 'example@chatroom');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('book_institution_meeting dry_run sends no request and does not block subsequent submission', async () => {
  const now2026 = () => Date.parse('2026-12-04T02:00:00Z');
  const dedupCache = new Map();
  let calls = 0;
  let posted = false;
  const stubRequest = async (apiPath) => {
    calls += 1;
    if (apiPath === BOOKING_API_PATH) {
      posted = true;
      return { code: 200, msg: '成功', data: null, success: true };
    }
    return {
      current_page_num: 1,
      total: posted ? 1 : 0,
      results: posted
        ? [{ roadshow_id: 'rs_1', title: 'Trainium 近况调研', start_time: '2026-12-05 10:00:00', transcribe_state: 1 }]
        : [],
    };
  };

  const preview = await bookInstitutionMeeting(
    {
      start_time: '2026-12-05T10:00:00',
      topic: 'Trainium 近况调研',
      link: 'https://meeting.example.com/dm/room1',
      dry_run: true,
    },
    stubRequest,
    {
      institutionChatId: 'example@chatroom',
      nowMs: now2026,
      dedupCache,
      pollInitialDelayMs: 0,
      pollIntervalMs: 1,
      pollTimeoutMs: 10,
      sleep: async () => {},
      log: () => {},
    },
  );
  assert.equal(preview.dry_run, true);
  assert.equal(preview.submitted, false);
  assert.equal(preview.content, '12 月 5 日 10:00\nTrainium 近况调研\nhttps://meeting.example.com/dm/room1');
  assert.equal(calls, 0);

  // Subsequent actual submission must not be deduplicated by the earlier dry_run
  const actual = await bookInstitutionMeeting(
    {
      start_time: '2026-12-05T10:00:00',
      topic: 'Trainium 近况调研',
      link: 'https://meeting.example.com/dm/room1',
      dry_run: false,
    },
    stubRequest,
    {
      institutionChatId: 'example@chatroom',
      nowMs: now2026,
      dedupCache,
      pollInitialDelayMs: 0,
      pollIntervalMs: 1,
      pollTimeoutMs: 10,
      sleep: async () => {},
      log: () => {},
    },
  );
  assert.equal(actual.submitted, true);
  assert.equal(actual.confirmed, true);
  assert.equal(actual.deduplicated, false);
  assert.equal(calls, 3); // pre-snapshot + POST + 1 poll
});

test('book_institution_meeting submits, polls booked list until confirmed, and handles poll timeout', async () => {
  let virtualNow = Date.parse('2026-12-04T02:00:00Z');
  const postBodies = [];
  const pollBodies = [];
  let posted = false;
  let postPollAttempt = 0;

  const confirmRequest = async (apiPath, options) => {
    const body = JSON.parse(options.body);
    if (apiPath === BOOKING_API_PATH) {
      posted = true;
      postBodies.push(body);
      return { code: 200, msg: '成功', data: null, success: true };
    }
    if (apiPath === '/summary/search/booked/list') {
      if (!posted) {
        return { current_page_num: 1, total: 0, results: [] };
      }
      pollBodies.push({ body, hasSignal: Boolean(options.signal) });
      postPollAttempt += 1;
      if (postPollAttempt === 1) {
        return { current_page_num: 1, total: 0, results: [] };
      }
      return {
        current_page_num: 1,
        total: 1,
        results: [
          {
            roadshow_id: 'rs_confirmed_42',
            title: 'Trainium 近况调研',
            start_time: '2026-12-05 10:00:00',
            transcribe_state: 1,
            password: 'should-be-stripped',
          },
        ],
      };
    }
    throw new Error(`unexpected path: ${apiPath}`);
  };

  const confirmedRes = await bookInstitutionMeeting(
    {
      start_time: '2026-12-05T02:00:00Z',
      topic: 'Trainium 近况调研',
      link: 'https://meeting.example.com/dm/abc',
    },
    confirmRequest,
    {
      institutionChatId: 'example@chatroom',
      nowMs: () => virtualNow,
      sleep: async (ms) => { virtualNow += ms; },
      pollInitialDelayMs: 1000,
      pollIntervalMs: 2000,
      pollTimeoutMs: 60000,
      dedupCache: new Map(),
      log: () => {},
    },
  );
  assert.equal(confirmedRes.submitted, true);
  assert.equal(confirmedRes.confirmed, true);
  assert.equal(confirmedRes.polls, 2);
  assert.equal(confirmedRes.task.roadshow_id, 'rs_confirmed_42');
  assert.equal(confirmedRes.task.state_name, '未开始');
  assert.equal(confirmedRes.task.password, undefined);
  assert.equal(postBodies.length, 1);
  assert.deepEqual(postBodies[0], {
    data_type: 10,
    business: 'institution',
    business_id: 'example@chatroom',
    content: '12 月 5 日 10:00\nTrainium 近况调研\nhttps://meeting.example.com/dm/abc',
  });
  assert.equal(pollBodies[0].hasSignal, true);
  assert.equal(pollBodies[0].body.own_subscribe_flag, true);
  assert.equal(pollBodies[0].body.query, 'Trainium 近况调研');
  assert.equal(pollBodies[0].body.start_time, Date.parse('2026-12-05T00:00:00.000+08:00'));
  assert.equal(pollBodies[0].body.end_time, Date.parse('2026-12-05T23:59:59.999+08:00'));

  // Timeout scenario: never shows up within 60s -> confirmed: false with hint
  let timeoutNow = Date.parse('2026-12-04T02:00:00Z');
  let timeoutPosted = false;
  let timeoutPolls = 0;
  const timeoutRequest = async (apiPath) => {
    if (apiPath === BOOKING_API_PATH) {
      timeoutPosted = true;
      return { code: 200, msg: '成功', data: null, success: true };
    }
    if (apiPath === '/summary/search/booked/list') {
      if (timeoutPosted) timeoutPolls += 1;
      return {
        current_page_num: 1,
        total: 1,
        // Wrong time (14:00 instead of 10:00) must not false-confirm
        results: [{ roadshow_id: 'rs_other', title: 'Trainium 近况调研', start_time: '2026-12-05 14:00:00', transcribe_state: 1 }],
      };
    }
    throw new Error(`unexpected path: ${apiPath}`);
  };
  const timeoutRes = await bookInstitutionMeeting(
    {
      start_time: '2026-12-05T10:00:00',
      topic: 'Trainium 近况调研',
      link: 'https://meeting.example.com/dm/abc',
    },
    timeoutRequest,
    {
      institutionChatId: 'example@chatroom',
      nowMs: () => timeoutNow,
      sleep: async (ms) => { timeoutNow += ms; },
      pollInitialDelayMs: 2000,
      pollIntervalMs: 15000,
      pollTimeoutMs: 60000,
      dedupCache: new Map(),
      log: () => {},
    },
  );
  assert.equal(timeoutRes.submitted, true);
  assert.equal(timeoutRes.confirmed, false);
  assert.equal(timeoutRes.task, null);
  assert.ok(timeoutPolls >= 2);
  assert.match(timeoutRes.message, /已提交，请稍后用\s*`?list_recording_tasks`?\s*核对/);
});

test('book_institution_meeting persists dedup across restarts (24h TTL), blocks timeout retry, and allows force=true', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-booking-dedup-'));
  const dedupStateFile = path.join(dir, 'alphaengine_booking_dedup.json');
  try {
    let virtualNow = Date.parse('2026-12-04T02:00:00Z');
    let postCount = 0;
    let shouldTimeout = true;
    let postedThisRound = false;

    const stubRequest = async (apiPath) => {
      if (apiPath === BOOKING_API_PATH) {
        postCount += 1;
        if (shouldTimeout) {
          throw Object.assign(new Error('The operation was aborted due to timeout'), { name: 'TimeoutError' });
        }
        postedThisRound = true;
        return { code: 200, msg: '成功', data: null, success: true };
      }
      return {
        current_page_num: 1,
        total: postedThisRound ? 1 : 0,
        results: postedThisRound
          ? [{ roadshow_id: `rs_${postCount}`, title: 'Trainium 近况调研', start_time: '2026-12-05 10:00:00', transcribe_state: 1 }]
          : [],
      };
    };

    const makeOpts = () => ({
      institutionChatId: 'example@chatroom',
      nowMs: () => virtualNow,
      sleep: async (ms) => { virtualNow += ms; },
      pollInitialDelayMs: 0,
      pollIntervalMs: 1000,
      pollTimeoutMs: 10000,
      dedupStateFile,
      dedupCache: new Map(), // simulate fresh process memory on each call
      log: () => {},
    });

    // 1. Timeout on POST -> returns status: "unknown" and persists dedup record
    const first = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00+08:00', topic: 'Trainium 近况调研', link: 'https://meeting.example.com/dm/dup1?pwd=secret' },
      stubRequest,
      makeOpts(),
    );
    assert.equal(postCount, 1);
    assert.equal(first.status, 'unknown');
    assert.equal(first.confirmed, false);
    assert.equal(first.deduplicated, false);
    assert.match(first.message, /可能已提交，请先用\s*`?list_recording_tasks`?\s*核对再决定是否重试/);

    // Disk file exists with 0600 permissions and stores NO link, passcode, or institution chat ID
    assert.equal(statSync(dedupStateFile).mode & 0o777, 0o600);
    const rawDisk = readFileSync(dedupStateFile, 'utf8');
    assert.equal(rawDisk.includes('pwd=secret'), false);
    assert.equal(rawDisk.includes('example@chatroom'), false);

    // 2. After simulated process restart (new dedupCache/memory), retry within 24h does NOT re-POST
    virtualNow += 12 * 3600 * 1000;
    shouldTimeout = false;
    const second = await bookInstitutionMeeting(
      { start_time: '2026-12-05T02:00:00Z', topic: 'Trainium 近况调研', link: 'https://meeting.example.com/dm/dup1?pwd=secret' },
      stubRequest,
      makeOpts(),
    );
    assert.equal(postCount, 1);
    assert.equal(second.deduplicated, true);
    assert.equal(second.status, 'unknown');
    assert.equal(second.confirmed, false);

    // 3. Explicit force=true bypasses persisted dedup record and submits
    const forced = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00+08:00', topic: 'Trainium 近况调研', link: 'https://meeting.example.com/dm/dup1?pwd=secret', force: true },
      stubRequest,
      makeOpts(),
    );
    assert.equal(postCount, 2);
    assert.equal(forced.deduplicated, false);
    assert.equal(forced.status, 'confirmed');
    assert.equal(forced.confirmed, true);
    assert.equal(forced.task.roadshow_id, 'rs_2');

    // 4. Within 24h after confirmed, duplicate call returns cached confirmed without re-POST
    virtualNow += 23 * 3600 * 1000;
    const cachedConfirmed = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00+08:00', topic: 'Trainium 近况调研', link: 'https://meeting.example.com/dm/dup1?pwd=secret' },
      stubRequest,
      makeOpts(),
    );
    assert.equal(postCount, 2);
    assert.equal(cachedConfirmed.deduplicated, true);
    assert.equal(cachedConfirmed.confirmed, true);

    // 5. After 24h TTL expires -> allows fresh submission again
    virtualNow += 2 * 3600 * 1000;
    postedThisRound = false;
    const afterTtl = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00+08:00', topic: 'Trainium 近况调研', link: 'https://meeting.example.com/dm/dup1?pwd=secret' },
      stubRequest,
      makeOpts(),
    );
    assert.equal(postCount, 3);
    assert.equal(afterTtl.deduplicated, false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('book_institution_meeting write request never fails over to a second account on quota or ambiguous error', async () => {
  const h = makeTestHarness();
  const origFetch = globalThis.fetch;
  try {
    const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 20 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: 'B', exp: nowSec + 20 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }] });
    h.manager.syncAccounts();

    // Case 1: ambiguous_retry ("无查看权限或额度已达上限") must NOT retry on account B
    const ambigAuths = [];
    globalThis.fetch = async (_url, init) => {
      ambigAuths.push(init.headers.Authorization);
      return new Response(JSON.stringify({ success: false, message: '无查看权限或额度已达上限' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };
    await assert.rejects(
      apiRequest(
        BOOKING_API_PATH,
        { method: 'POST', body: JSON.stringify({ data_type: 10, business: 'institution', business_id: 'example@chatroom', content: 'test' }) },
        h.manager,
      ),
      /无查看权限或额度已达上限/,
    );
    assert.deepEqual(ambigAuths, [`Bearer ${tokenA}`]);

    // Case 2: HTTP 429 quota error on write must NOT resend on account B
    const quotaAuths = [];
    globalThis.fetch = async (_url, init) => {
      quotaAuths.push(init.headers.Authorization);
      return new Response(JSON.stringify({ status_code: 429, message: 'Too Many Requests' }), {
        status: 429,
        headers: { 'Content-Type': 'application/json' },
      });
    };
    await assert.rejects(
      apiRequest(
        BOOKING_API_PATH,
        { method: 'POST', body: JSON.stringify({ data_type: 10, business: 'institution', business_id: 'example@chatroom', content: 'test' }) },
        h.manager,
      ),
      /429/,
    );
    assert.deepEqual(quotaAuths, [`Bearer ${tokenA}`]);
  } finally {
    globalThis.fetch = origFetch;
    h.cleanup();
  }
});

test('book_institution_meeting strict confirmation: ignores old same-name/minute task, rejects substring/publish_time mismatch, paginates full day, flags ambiguity, and supports ID/link confirmation', async () => {
  const baseNow = Date.parse('2026-12-04T02:00:00Z');

  // 1. Old booking with identical topic & minute already in pre-snapshot MUST NOT be misattributed,
  //    and unconfirmed result MUST NOT be cached as confirmed!
  {
    let now = baseNow;
    const dedupCache = new Map();
    const dedupMemoryEntries = new Map();
    let postCalls = 0;
    const oldRow = { roadshow_id: 'rs_old_same', title: '芯片会议', start_time: '2026-12-05 10:00:00', transcribe_state: 1 };
    // Also a newly appeared misleading row: substring title + mismatched start_time (11:00) with matching publish_time (10:00)
    const misleadingRow = {
      roadshow_id: 'rs_mislead',
      title: '芯片会议复盘',
      start_time: '2026-12-05 11:00:00',
      publish_time: '2026-12-05 10:00:00',
      transcribe_state: 1,
    };
    const req = async (apiPath) => {
      if (apiPath === BOOKING_API_PATH) {
        postCalls += 1;
        return { code: 200, msg: '成功', data: null, success: true };
      }
      return {
        current_page_num: 1,
        total: postCalls ? 2 : 1,
        results: postCalls ? [oldRow, misleadingRow] : [oldRow],
      };
    };
    const opts = {
      institutionChatId: 'example@chatroom',
      nowMs: () => now,
      sleep: async (ms) => { now += ms; },
      pollInitialDelayMs: 0,
      pollIntervalMs: 1000,
      pollTimeoutMs: 2000,
      dedupCache,
      dedupMemoryEntries,
      dedupStateFile: null,
      log: () => {},
    };
    const res1 = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: '芯片会议', link: 'https://meeting.example.com/dm/new' },
      req,
      opts,
    );
    assert.equal(res1.confirmed, false);
    assert.equal(res1.status, 'submitted_unconfirmed');
    assert.equal(res1.task, null);

    // Repeat call hits dedup without re-POST and still returns confirmed: false (never cached as confirmed)
    const res2 = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: '芯片会议', link: 'https://meeting.example.com/dm/new' },
      req,
      opts,
    );
    assert.equal(postCalls, 1);
    assert.equal(res2.deduplicated, true);
    assert.equal(res2.confirmed, false);
    assert.equal(res2.status, 'submitted_unconfirmed');
  }

  // 2. Multi-page full-day fetch: new matching task appears on page 2 while page 1 has old items
  {
    let now = baseNow;
    let posted = false;
    const seenPages = [];
    const req = async (apiPath, options) => {
      if (apiPath === BOOKING_API_PATH) {
        posted = true;
        return { code: 200, msg: '成功', data: null, success: true };
      }
      const body = JSON.parse(options.body);
      if (posted) seenPages.push(body.page_num);
      const page1 = [
        { roadshow_id: 'rs_p1_a', title: '芯片会议', start_time: '2026-12-05 10:00:00', transcribe_state: 1 },
        { roadshow_id: 'rs_p1_b', title: '芯片会议', start_time: '2026-12-05 14:00:00', transcribe_state: 1 },
      ];
      const page2 = posted
        ? [{ roadshow_id: 'rs_p2_new', title: '芯片会议', start_time: '2026-12-05 10:00:00', transcribe_state: 1 }]
        : [];
      const total = page1.length + page2.length;
      return {
        current_page_num: body.page_num,
        total,
        results: body.page_num === 1 ? page1 : page2,
      };
    };
    const res = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: '芯片会议', link: 'https://meeting.example.com/dm/p2' },
      req,
      {
        institutionChatId: 'example@chatroom',
        nowMs: () => now,
        sleep: async (ms) => { now += ms; },
        pollInitialDelayMs: 0,
        pollIntervalMs: 1000,
        pollTimeoutMs: 5000,
        pageSize: 2,
        dedupCache: new Map(),
        log: () => {},
      },
    );
    assert.equal(res.confirmed, true);
    assert.equal(res.task.roadshow_id, 'rs_p2_new');
    assert.equal(res.match_by, 'snapshot_diff');
    assert.deepEqual(seenPages, [1, 2]);
  }

  // 3. Multiple new matching rows -> ambiguous -> confirmed: false with explanation
  {
    let now = baseNow;
    let posted = false;
    const req = async (apiPath) => {
      if (apiPath === BOOKING_API_PATH) {
        posted = true;
        return { code: 200, msg: '成功', data: null, success: true };
      }
      return {
        current_page_num: 1,
        total: posted ? 2 : 0,
        results: posted
          ? [
              { roadshow_id: 'rs_dup_1', title: '芯片会议', start_time: '2026-12-05 10:00:00', transcribe_state: 1 },
              { roadshow_id: 'rs_dup_2', title: '芯片会议', start_time: '2026-12-05 10:00:00', transcribe_state: 1 },
            ]
          : [],
      };
    };
    const res = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: '芯片会议', link: 'https://meeting.example.com/dm/amb' },
      req,
      {
        institutionChatId: 'example@chatroom',
        nowMs: () => now,
        sleep: async (ms) => { now += ms; },
        pollInitialDelayMs: 0,
        pollIntervalMs: 1000,
        pollTimeoutMs: 5000,
        dedupCache: new Map(),
        log: () => {},
      },
    );
    assert.equal(res.confirmed, false);
    assert.equal(res.task, null);
    assert.match(res.message, /多条/);
  }

  // 4. Confirm by task_id returned from POST, or by exact link when row exposes meeting_url
  {
    let now = baseNow;
    let posted = false;
    const idReq = async (apiPath) => {
      if (apiPath === BOOKING_API_PATH) {
        posted = true;
        return { code: 200, success: true, roadshow_id: 'rs_exact_id' };
      }
      return {
        current_page_num: 1,
        total: posted ? 2 : 0,
        results: posted
          ? [
              { roadshow_id: 'rs_other_id', title: '芯片会议', start_time: '2026-12-05 10:00:00', transcribe_state: 1 },
              { roadshow_id: 'rs_exact_id', title: '芯片会议（改名）', start_time: '2026-12-05 10:00:00', transcribe_state: 1 },
            ]
          : [],
      };
    };
    const idRes = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: '芯片会议', link: 'https://meeting.example.com/dm/id1' },
      idReq,
      {
        institutionChatId: 'example@chatroom',
        nowMs: () => now,
        sleep: async (ms) => { now += ms; },
        pollInitialDelayMs: 0,
        pollIntervalMs: 1000,
        pollTimeoutMs: 5000,
        dedupCache: new Map(),
        log: () => {},
      },
    );
    assert.equal(idRes.confirmed, true);
    assert.equal(idRes.match_by, 'task_id');
    assert.equal(idRes.task.roadshow_id, 'rs_exact_id');

    posted = false;
    const linkReq = async (apiPath) => {
      if (apiPath === BOOKING_API_PATH) {
        posted = true;
        return { code: 200, success: true, data: null };
      }
      return {
        current_page_num: 1,
        total: posted ? 2 : 0,
        results: posted
          ? [
              { roadshow_id: 'rs_wrong_link', title: '芯片会议', start_time: '2026-12-05 10:00:00', meeting_url: 'https://meeting.example.com/dm/other', transcribe_state: 1 },
              { roadshow_id: 'rs_right_link', title: '芯片会议', start_time: '2026-12-05 10:00:00', meeting_url: 'https://meeting.example.com/dm/target', transcribe_state: 1 },
            ]
          : [],
      };
    };
    const linkRes = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: '芯片会议', link: 'https://meeting.example.com/dm/target' },
      linkReq,
      {
        institutionChatId: 'example@chatroom',
        nowMs: () => now,
        sleep: async (ms) => { now += ms; },
        pollInitialDelayMs: 0,
        pollIntervalMs: 1000,
        pollTimeoutMs: 5000,
        dedupCache: new Map(),
        log: () => {},
      },
    );
    assert.equal(linkRes.confirmed, true);
    assert.equal(linkRes.match_by, 'link');
    assert.equal(linkRes.task.roadshow_id, 'rs_right_link');
    // Sanitized output still omits raw URL
    assert.equal(linkRes.task.meeting_url, '[link omitted]');
  }
});

test('book_institution_meeting audit log omits tokens, truncated URL secrets, and note passcodes, and uses dedicated write quota via apiRequest', async () => {
  const logs = [];
  const fakeToken = makeFakeJwt({ user_id: 'acc_log', exp: Math.floor(Date.now() / 1000) + 86400 });
  const fullLink = 'https://meeting.tencent.com/dm/secret-room-987?pwd=my-secret-pass&token=abc123456';

  let posted = false;
  const stubRequest = async (apiPath) => {
    if (apiPath === BOOKING_API_PATH) {
      posted = true;
      return { code: 200, msg: '成功', data: null, success: true };
    }
    return {
      current_page_num: 1,
      total: posted ? 1 : 0,
      results: posted
        ? [{ roadshow_id: 'rs_log_1', title: 'AI 芯片调研', start_time: '2026-12-05 10:00:00', transcribe_state: 1 }]
        : [],
    };
  };

  await bookInstitutionMeeting(
    {
      start_time: '2026-12-05T10:00:00',
      topic: 'AI 芯片调研',
      link: fullLink,
      note: '密码 secret-note-pass',
    },
    stubRequest,
    {
      institutionChatId: 'example@chatroom',
      nowMs: () => Date.parse('2026-12-04T02:00:00Z'),
      sleep: async () => {},
      pollInitialDelayMs: 0,
      pollIntervalMs: 1,
      pollTimeoutMs: 10,
      dedupCache: new Map(),
      knownSecrets: [fakeToken],
      log: (line) => logs.push(line),
    },
  );

  assert.equal(logs.length, 1);
  const logLine = logs[0];
  assert.ok(logLine.includes('2026-12-05 10:00'));
  assert.ok(logLine.includes('AI 芯片调研'));
  assert.ok(logLine.includes('confirmed'));
  assert.ok(logLine.includes('meeting.tencent.com'));
  assert.equal(logLine.includes(fakeToken), false);
  assert.equal(logLine.includes('secret-room-987'), false);
  assert.equal(logLine.includes('my-secret-pass'), false);
  assert.equal(logLine.includes('secret-note-pass'), false);
  assert.equal(logLine.includes('example@chatroom'), false);

  // Failure log with truncated URL & echoed note passcode must redact both
  const failLogs = [];
  const truncatedEchoErr = Object.assign(
    new Error('E_UPSTREAM_API: rejected echo https://meeting.tencent.com/dm/secret-room-987?pwd=my-secr and note 密码 secret-note-pass'),
    { httpStatus: 400, upstreamBody: { success: false, msg: 'bad' } },
  );
  await assert.rejects(
    bookInstitutionMeeting(
      {
        start_time: '2026-12-05T10:00:00',
        topic: 'AI 芯片调研',
        link: fullLink,
        note: '密码 secret-note-pass',
      },
      async (apiPath) => {
        if (apiPath === BOOKING_API_PATH) throw truncatedEchoErr;
        return { current_page_num: 1, total: 0, results: [] };
      },
      {
        institutionChatId: 'example@chatroom',
        nowMs: () => Date.parse('2026-12-04T02:00:00Z'),
        dedupCache: new Map(),
        knownSecrets: [fakeToken],
        log: (line) => failLogs.push(line),
      },
    ),
    /E_UPSTREAM_API/,
  );
  assert.equal(failLogs.length, 1);
  assert.equal(failLogs[0].includes('secret-room-987'), false);
  assert.equal(failLogs[0].includes('my-secr'), false);
  assert.equal(failLogs[0].includes('secret-note-pass'), false);
  assert.ok(failLogs[0].includes('meeting.tencent.com'));

  // Quota rule & fetchWithToken full-path support for /alphameeting/...
  const warnings = [];
  const quotaType = resolveEndpointQuotaType(BOOKING_API_PATH, (m) => warnings.push(m));
  assert.equal(quotaType, 'write');
  assert.notEqual(quotaType, 'read');
  assert.equal(warnings.length, 0);
  assert.ok(TOOLS.book_institution_meeting);

  const origFetch = globalThis.fetch;
  const seenUrls = [];
  globalThis.fetch = async (url) => {
    seenUrls.push(String(url));
    return new Response(JSON.stringify({ code: 200, msg: '成功', data: null, success: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  };
  try {
    const res = await fetchWithToken(
      BOOKING_API_PATH,
      { method: 'POST', body: JSON.stringify({ data_type: 10, business: 'institution', business_id: 'example@chatroom', content: 'test' }) },
      fakeToken,
    );
    assert.equal(seenUrls[0], `https://www.alphaengine.top${BOOKING_API_PATH}`);
    assert.equal(res.code, 200);
    assert.equal(res.success, true);

    // Exhausting read quota must not block booking write quota, and write quota exhaustion must not mark read quota
    const h = makeTestHarness();
    try {
      const nowSec = Math.floor(Date.parse('2026-11-19T02:00:00Z') / 1000);
      const tokA = makeFakeJwt({ user_id: 'acc_a', exp: nowSec + 20 * 86400 });
      h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokA, exp: nowSec + 20 * 86400 }] });
      h.manager.syncAccounts();

      await assert.rejects(
        h.manager.executeWithFailover('read', async () => { throw new Error('E_UPSTREAM_HTTP: HTTP 429'); }),
        /429/,
      );
      const writeRes = await apiRequest(
        BOOKING_API_PATH,
        { method: 'POST', body: JSON.stringify({ data_type: 10, business: 'institution', business_id: 'example@chatroom', content: 'test' }) },
        h.manager,
      );
      assert.equal(writeRes.success, true);
    } finally {
      h.cleanup();
    }
  } finally {
    globalThis.fetch = origFetch;
  }
});

test('book_institution_meeting R3: unknown omits error field, write-ahead submitting survives crash/restart, strict boolean force, and Beijing-minute dedup key', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-booking-r3-'));
  const dedupStateFile = path.join(dir, 'alphaengine_booking_dedup.json');
  try {
    let virtualNow = Date.parse('2026-12-04T02:00:00Z');
    let postCount = 0;
    let sawSubmittingOnDiskBeforePost = false;

    // 1. Write-ahead "submitting" persisted BEFORE POST executes; timeout returns status: "unknown" WITHOUT "error" key
    const timeoutReq = async (apiPath) => {
      if (apiPath === BOOKING_API_PATH) {
        postCount += 1;
        const diskBeforePost = JSON.parse(readFileSync(dedupStateFile, 'utf8'));
        const entries = Object.values(diskBeforePost.entries || {});
        sawSubmittingOnDiskBeforePost = entries.length === 1 && entries[0].status === 'submitting';
        throw Object.assign(new Error('The operation was aborted due to timeout'), { name: 'TimeoutError' });
      }
      return { current_page_num: 1, total: 0, results: [] };
    };

    const makeOpts = () => ({
      institutionChatId: 'example@chatroom',
      nowMs: () => virtualNow,
      sleep: async (ms) => { virtualNow += ms; },
      pollInitialDelayMs: 0,
      pollIntervalMs: 1000,
      pollTimeoutMs: 5000,
      dedupStateFile,
      dedupCache: new Map(),
      log: () => {},
    });

    const r1 = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00+08:00', topic: 'NVIDIA Call', link: 'https://meeting.example.com/dm/r3' },
      timeoutReq,
      makeOpts(),
    );
    assert.equal(sawSubmittingOnDiskBeforePost, true);
    assert.equal(r1.status, 'unknown');
    assert.equal('error' in r1, false);
    assert.ok(typeof r1.note === 'string' && r1.note.length > 0);
    assert.match(r1.message, /可能已提交，请先用\s*`?list_recording_tasks`?\s*核对再决定是否重试/);

    // 2. Non-boolean force ("false", "true", 1) must NOT bypass dedup; different seconds in same Beijing minute share dedup key
    for (const badForce of ['false', 'true', 1]) {
      const replay = await bookInstitutionMeeting(
        {
          start_time: '2026-12-05T10:00:30+08:00',
          topic: 'NVIDIA Call',
          link: 'https://meeting.example.com/dm/r3',
          force: badForce,
        },
        timeoutReq,
        makeOpts(),
      );
      assert.equal(postCount, 1);
      assert.equal(replay.deduplicated, true);
      assert.equal(replay.status, 'unknown');
      assert.equal('error' in replay, false);
    }

    // 3. Simulate mid-POST crash leaving a "submitting" record on disk -> after restart treated as "unknown" without re-POST
    const crashFile = path.join(dir, 'crash_dedup.json');
    let crashPosts = 0;
    let releaseCrashPost;
    const crashPostStarted = new Promise((resolve) => { releaseCrashPost = resolve; });
    const hangPromise = bookInstitutionMeeting(
      { start_time: '2026-12-05T14:00:00+08:00', topic: 'Crash Test', link: 'https://meeting.example.com/dm/crash' },
      async (apiPath) => {
        if (apiPath === BOOKING_API_PATH) {
          crashPosts += 1;
          releaseCrashPost();
          return new Promise(() => {}); // simulates process killed mid-POST
        }
        return { current_page_num: 1, total: 0, results: [] };
      },
      { ...makeOpts(), dedupStateFile: crashFile },
    );
    void hangPromise;
    await crashPostStarted;
    const rawCrashDisk = JSON.parse(readFileSync(crashFile, 'utf8'));
    assert.equal(Object.values(rawCrashDisk.entries)[0].status, 'submitting');

    // Fresh process (empty dedupCache) reading crashFile sees "submitting" -> returns status: "unknown", no re-POST
    const afterRestart = await bookInstitutionMeeting(
      { start_time: '2026-12-05T14:00:45+08:00', topic: 'Crash Test', link: 'https://meeting.example.com/dm/crash' },
      async () => {
        crashPosts += 1;
        return { code: 200, success: true };
      },
      { ...makeOpts(), dedupStateFile: crashFile },
    );
    assert.equal(crashPosts, 1);
    assert.equal(afterRestart.deduplicated, true);
    assert.equal(afterRestart.status, 'unknown');
    assert.equal(afterRestart.confirmed, false);
    assert.equal('error' in afterRestart, false);

    // 4. Definite 400 error clears the write-ahead "submitting" record so retry succeeds without force
    const defFile = path.join(dir, 'def_err.json');
    let defPosts = 0;
    await assert.rejects(
      bookInstitutionMeeting(
        { start_time: '2026-12-05T15:00:00+08:00', topic: 'Def Err', link: 'https://meeting.example.com/dm/def' },
        async (apiPath) => {
          if (apiPath === BOOKING_API_PATH) {
            defPosts += 1;
            const err = new Error('E_UPSTREAM_HTTP: HTTP 400: invalid');
            err.httpStatus = 400;
            err.upstreamBody = { message: 'invalid' };
            throw err;
          }
          return { current_page_num: 1, total: 0, results: [] };
        },
        { ...makeOpts(), dedupStateFile: defFile },
      ),
      /HTTP 400/,
    );
    assert.equal(defPosts, 1);
    const afterDefErrDisk = JSON.parse(readFileSync(defFile, 'utf8'));
    assert.equal(Object.keys(afterDefErrDisk.entries).length, 0);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('book_institution_meeting R3: strict confirmation enforces complete list (for ID/link/snapshot), pre-snapshot for link, case-sensitive trimmed topic, and no publish_time fallback', async () => {
  const baseNow = Date.parse('2026-12-04T02:00:00Z');
  const makeOpts = (nowRef) => ({
    institutionChatId: 'example@chatroom',
    nowMs: () => nowRef.now,
    sleep: async (ms) => { nowRef.now += ms; },
    pollInitialDelayMs: 0,
    pollIntervalMs: 1000,
    pollTimeoutMs: 2000,
    dedupCache: new Map(),
    dedupStateFile: null,
    log: () => {},
  });

  // 1. Incomplete list (total=2, page 1 has 1 row, page 2 empty) -> confirmed: false even for ID, link, and snapshot_diff
  for (const mode of ['id', 'link', 'snapshot']) {
    const nowRef = { now: baseNow };
    let posted = false;
    const req = async (apiPath, options) => {
      if (apiPath === BOOKING_API_PATH) {
        posted = true;
        return mode === 'id' ? { code: 200, success: true, roadshow_id: 'rs_inc_1' } : { code: 200, success: true, data: null };
      }
      const body = JSON.parse(options.body);
      if (!posted) return { current_page_num: 1, total: 0, results: [] };
      if (body.page_num === 1) {
        return {
          current_page_num: 1,
          total: 2,
          results: [
            {
              roadshow_id: 'rs_inc_1',
              title: 'NVIDIA Call',
              start_time: '2026-12-05 10:00:00',
              ...(mode === 'link' ? { meeting_url: 'https://meeting.example.com/dm/inc' } : {}),
              transcribe_state: 1,
            },
          ],
        };
      }
      return { current_page_num: body.page_num, total: 2, results: [] };
    };
    const res = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: 'NVIDIA Call', link: 'https://meeting.example.com/dm/inc' },
      req,
      makeOpts(nowRef),
    );
    assert.equal(res.confirmed, false, `mode=${mode} must not confirm on incomplete list`);
    assert.equal(res.status, 'submitted_unconfirmed');
  }

  // 2. Pre-snapshot fails OR link row already existed in pre-snapshot -> link confirmation MUST return confirmed: false
  {
    const nowRef = { now: baseNow };
    let posted = false;
    const preFailReq = async (apiPath) => {
      if (apiPath === BOOKING_API_PATH) {
        posted = true;
        return { code: 200, success: true, data: null };
      }
      if (!posted) throw new Error('E_UPSTREAM_HTTP: HTTP 500: snapshot failed');
      return {
        current_page_num: 1,
        total: 1,
        results: [
          {
            roadshow_id: 'rs_old_link',
            title: 'NVIDIA Call',
            start_time: '2026-12-05 10:00:00',
            meeting_url: 'https://meeting.example.com/dm/same-link',
            transcribe_state: 1,
          },
        ],
      };
    };
    const rPreFail = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: 'NVIDIA Call', link: 'https://meeting.example.com/dm/same-link' },
      preFailReq,
      makeOpts(nowRef),
    );
    assert.equal(rPreFail.confirmed, false);
    assert.equal(rPreFail.status, 'submitted_unconfirmed');

    // Old link row present in pre-snapshot -> not new -> must not confirm
    const oldLinkRow = {
      roadshow_id: 'rs_old_link',
      title: 'NVIDIA Call',
      start_time: '2026-12-05 10:00:00',
      meeting_url: 'https://meeting.example.com/dm/same-link',
      transcribe_state: 1,
    };
    const rOldLink = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: 'NVIDIA Call', link: 'https://meeting.example.com/dm/same-link' },
      async (apiPath) => {
        if (apiPath === BOOKING_API_PATH) return { code: 200, success: true, data: null };
        return { current_page_num: 1, total: 1, results: [oldLinkRow] };
      },
      makeOpts({ now: baseNow }),
    );
    assert.equal(rOldLink.confirmed, false);
    assert.equal(rOldLink.status, 'submitted_unconfirmed');
  }

  // 3. Topic comparison is exact trimmed (case-sensitive) and publish_time fallback is removed
  {
    let posted = false;
    const resCaseMismatch = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: 'NVIDIA Call', link: 'https://meeting.example.com/dm/case' },
      async (apiPath) => {
        if (apiPath === BOOKING_API_PATH) {
          posted = true;
          return { code: 200, success: true, data: null };
        }
        return {
          current_page_num: 1,
          total: posted ? 2 : 0,
          results: posted
            ? [
                // Lowercase topic must NOT match "NVIDIA Call"
                { roadshow_id: 'rs_lower', title: 'nvidia call', start_time: '2026-12-05 10:00:00', transcribe_state: 1 },
                // publish_time only (no start_time) must NOT confirm
                { roadshow_id: 'rs_pub_only', title: 'NVIDIA Call', publish_time: '2026-12-05 10:00:00', transcribe_state: 1 },
              ]
            : [],
        };
      },
      makeOpts({ now: baseNow }),
    );
    assert.equal(resCaseMismatch.confirmed, false);
    assert.equal(resCaseMismatch.status, 'submitted_unconfirmed');

    // Exact topic with leading/trailing whitespace still confirms
    posted = false;
    const resTrimmedExact = await bookInstitutionMeeting(
      { start_time: '2026-12-05T10:00:00', topic: 'NVIDIA Call', link: 'https://meeting.example.com/dm/trim' },
      async (apiPath) => {
        if (apiPath === BOOKING_API_PATH) {
          posted = true;
          return { code: 200, success: true, data: null };
        }
        return {
          current_page_num: 1,
          total: posted ? 1 : 0,
          results: posted
            ? [{ roadshow_id: 'rs_trim_ok', title: '  NVIDIA Call  ', start_time: '2026-12-05 10:00:00', transcribe_state: 1 }]
            : [],
        };
      },
      makeOpts({ now: baseNow }),
    );
    assert.equal(resTrimmedExact.confirmed, true);
    assert.equal(resTrimmedExact.task.roadshow_id, 'rs_trim_ok');
  }
});

test('book_institution_meeting refuses to POST when the write-ahead dedup record cannot be saved', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'ae-booking-presave-'));
  const blocker = path.join(dir, 'blocker');
  writeFileSync(blocker, 'not a directory');
  try {
    let postCount = 0;
    const req = async (apiPath) => {
      if (apiPath === BOOKING_API_PATH) {
        postCount += 1;
        return { status: 'reserve_success' };
      }
      return { current_page_num: 1, total: 0, results: [] };
    };
    let virtualNow = Date.parse('2026-12-04T02:00:00Z');
    await assert.rejects(
      bookInstitutionMeeting(
        { start_time: '2026-12-05T10:00:00+08:00', topic: 'Presave Call', link: 'https://meeting.example.com/dm/presave' },
        req,
        {
          institutionChatId: 'example@chatroom',
          nowMs: () => virtualNow,
          sleep: async (ms) => { virtualNow += ms; },
          pollInitialDelayMs: 0,
          pollIntervalMs: 1000,
          pollTimeoutMs: 2000,
          dedupStateFile: path.join(blocker, 'alphaengine_booking_dedup.json'),
          dedupCache: new Map(),
          log: () => {},
        },
      ),
      /E_DEDUP_STORE/,
    );
    assert.equal(postCount, 0);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('upstream auth rejection classifier only matches explicit session phrases and transport HTTP 401, ignoring broad phrases and success:true', () => {
  assert.equal(
    classifyUpstreamError(new Error('E_UPSTREAM_API: 用户状态发生变更，刷新 token')),
    'auth',
  );
  assert.equal(
    classifyUpstreamError({
      httpStatus: 200,
      transportStatus: 200,
      upstreamBody: { success: false, message: '用户状态发生变更，刷新 token' },
    }),
    'auth',
  );
  assert.equal(
    classifyUpstreamError({
      httpStatus: 500,
      transportStatus: 401,
      upstreamBody: { status_code: 500, message: 'opaque server error' },
    }),
    'auth',
  );
  assert.equal(
    classifyUpstreamError({
      httpStatus: 401,
      transportStatus: 401,
      message: 'E_UPSTREAM_RESPONSE: HTTP 401, non-JSON response',
    }),
    'auth',
  );
  // Body status_code: 401 with transport HTTP 200 and no explicit phrase must NOT classify as auth
  assert.equal(
    classifyUpstreamError({
      httpStatus: 401,
      transportStatus: 200,
      upstreamBody: { status_code: 401, message: 'body status 401 without session phrase' },
    }),
    'none',
  );
  // Broad substrings (未登录 / 登录已过期 / Unauthorized / invalid_token) must NOT classify as auth on HTTP 200
  for (const msg of ['未登录', '登录已过期', '登录失效', 'Unauthorized', 'invalid_token']) {
    assert.equal(
      classifyUpstreamError({
        httpStatus: 200,
        transportStatus: 200,
        upstreamBody: { success: false, message: msg },
      }),
      'none',
      `broad phrase "${msg}" must not trigger auth rejection`,
    );
  }
  // success: true responses must NEVER classify as failure
  assert.equal(
    classifyUpstreamError({
      httpStatus: 200,
      transportStatus: 200,
      upstreamBody: { success: true, message: '用户状态发生变更，刷新 token', data: { items: [] } },
    }),
    'none',
  );
  // Plain HTTP 403 (e.g. single-document permission denial) must NOT classify as login failure
  assert.equal(
    classifyUpstreamError({
      httpStatus: 403,
      transportStatus: 403,
      upstreamBody: { message: 'Forbidden' },
    }),
    'none',
  );
  assert.equal(
    classifyUpstreamError({
      httpStatus: 403,
      transportStatus: 403,
      upstreamBody: { message: '无查看权限' },
    }),
    'none',
  );
  assert.equal(
    classifyUpstreamError(new Error('E_UPSTREAM_HTTP: HTTP 403: Forbidden')),
    'none',
  );
  // HTTP 403 with explicit login-invalid phrase still matches by phrase
  assert.equal(
    classifyUpstreamError({
      httpStatus: 403,
      transportStatus: 403,
      upstreamBody: { message: '用户状态发生变更，刷新 token' },
    }),
    'auth',
  );
  // Transport HTTP 401 takes precedence over body quota/args/ambiguous classifications
  assert.equal(
    classifyUpstreamError({
      httpStatus: 429,
      transportStatus: 401,
      upstreamBody: { status_code: 429, message: 'quota_exceeded' },
    }),
    'auth',
  );
  assert.equal(
    classifyUpstreamError({
      httpStatus: 400,
      transportStatus: 401,
      upstreamBody: { error_code: 'E_BAD_ARGS', message: '参数错误' },
    }),
    'auth',
  );
  // Must NOT override ambiguous_retry, quota, or bad-args / echoed params on non-401 transport
  assert.equal(
    classifyUpstreamError({
      httpStatus: 403,
      transportStatus: 403,
      upstreamBody: { message: '无查看权限或额度已达上限' },
    }),
    'ambiguous_retry',
  );
  assert.equal(
    classifyUpstreamError({
      httpStatus: 429,
      transportStatus: 429,
      upstreamBody: { status_code: 429, message: '用户状态发生变更，刷新 token' },
    }),
    'quota',
  );
  assert.equal(
    classifyUpstreamError({
      httpStatus: 400,
      transportStatus: 400,
      upstreamBody: { message: 'invalid query', params: { query: '用户状态发生变更，刷新 token' } },
    }),
    'none',
  );
  assert.equal(
    classifyUpstreamError(new Error('E_BAD_ARGS: 刷新 token')),
    'none',
  );
});

test('upstream login rejection uses transport status, strips upstream body from status, and orders by monotonic seq + credential generation', async () => {
  const startMs = Date.parse('2026-12-07T10:00:00Z');
  const h = makeTestHarness(startMs);
  const origFetch = globalThis.fetch;

  async function callHealth(handler) {
    let statusCode = 0;
    let bodyText = '';
    await handler(
      { method: 'GET', url: '/health' },
      {
        writeHead(code) { statusCode = code; },
        end(text) { bodyText = String(text || ''); },
      },
    );
    return { statusCode, bodyText, json: JSON.parse(bodyText) };
  }

  try {
    const nowSec = Math.floor(startMs / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: '主账号', mobile: '13800001234', exp: nowSec + 20 * 86400 });
    h.setDesktop({
      appRunning: true,
      candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400, nickname: '主账号', phoneLast4: '1234' }],
    });

    const handler = createHttpHandler(h.manager);

    // 1. Healthy baseline + success:true with session-like text never fails or marks rejection
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({ success: true, message: '用户状态发生变更，刷新 token', data: { results: ['ok'] } }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    const successWithText = await apiRequest('/summary/search/list/new', { method: 'POST', body: '{}' }, h.manager);
    assert.deepEqual(successWithText, { results: ['ok'] });

    const healthBefore = await callHealth(handler);
    assert.equal(healthBefore.statusCode, 200);
    assert.equal(healthBefore.json.ok, true);
    assert.equal(healthBefore.json.authenticated, true);
    assert.equal(healthBefore.json.auth_reason, null);
    assert.equal(healthBefore.json.upstream_auth_rejected, null);
    assert.equal(healthBefore.json.status, 'ready');
    assert.equal(healthBefore.bodyText.includes(tokenA), false);

    // 2. Upstream returns "用户状态发生变更，刷新 token" -> /health & auth_status mark upstream_rejected WITHOUT upstream body text
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({ success: false, message: `用户状态发生变更，刷新 token (upstream-secret-${tokenA})` }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );

    await assert.rejects(
      apiRequest('/summary/search/list/new', { method: 'POST', body: '{}' }, h.manager),
      /E_UPSTREAM_API:.*用户状态发生变更，刷新 token/,
    );

    const healthRejected = await callHealth(handler);
    assert.equal(healthRejected.statusCode, 200);
    assert.equal(healthRejected.json.ok, true);
    assert.equal(healthRejected.json.authenticated, false);
    assert.equal(healthRejected.json.auth_reason, 'upstream_rejected');
    assert.equal(healthRejected.json.status, 'token_expired');
    assert.deepEqual(healthRejected.json.upstream_auth_rejected, {
      rejected_at: '2026-12-07T10:00:00.000Z',
      user_id: 'acc_a',
      reason: 'upstream_rejected',
    });
    assert.equal('message' in healthRejected.json.upstream_auth_rejected, false);
    assert.equal(healthRejected.bodyText.includes('upstream-secret'), false);
    assert.equal(healthRejected.bodyText.includes(tokenA), false);

    const statusRejected = await authStatus({}, h.manager);
    assert.equal(statusRejected.authenticated, false);
    assert.equal(statusRejected.auth_reason, 'upstream_rejected');
    assert.deepEqual(statusRejected.upstream_auth_rejected, {
      rejected_at: '2026-12-07T10:00:00.000Z',
      user_id: 'acc_a',
      reason: 'upstream_rejected',
    });
    assert.equal('message' in statusRejected.upstream_auth_rejected, false);
    assert.equal(JSON.stringify(statusRejected).includes(tokenA), false);

    // 3. Subsequent successful call clears mark EVEN WITH FROZEN CLOCK (monotonic sequence, not ms timestamp)
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ success: true, data: { results: [] } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });

    const okRes = await apiRequest('/summary/search/list/new', { method: 'POST', body: '{}' }, h.manager);
    assert.deepEqual(okRes, { results: [] });

    const healthRecovered = await callHealth(handler);
    assert.equal(healthRecovered.json.authenticated, true);
    assert.equal(healthRecovered.json.auth_reason, null);
    assert.equal(healthRecovered.json.upstream_auth_rejected, null);
    assert.equal(healthRecovered.json.status, 'ready');

    // 4. Transport status vs body status_code:
    // 4a. HTTP 200 with body status_code: 401 (no session phrase) must NOT set upstream_rejected
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ status_code: 401, message: 'body status 401 only' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    await assert.rejects(
      apiRequest('/summary/search/list/new', { method: 'POST', body: '{}' }, h.manager),
      (err) => err.httpStatus === 401 && err.transportStatus === 200,
    );
    const healthAfterBody401 = await callHealth(handler);
    assert.equal(healthAfterBody401.json.authenticated, true);
    assert.equal(healthAfterBody401.json.auth_reason, null);

    // 4b. Transport HTTP 401 with body status_code: 429 MUST still classify as auth & set upstream_rejected,
    //     and an earlier in-flight success (same frozen timestamp!) must NOT clear it
    let releaseSlowSuccess;
    const slowSuccessPromise = h.manager.executeWithFailover(
      'search',
      () => new Promise((resolve) => { releaseSlowSuccess = () => resolve({ ok: true }); }),
    );

    globalThis.fetch = async () =>
      new Response(JSON.stringify({ status_code: 429, message: 'quota_exceeded' }), {
        status: 401,
        headers: { 'Content-Type': 'application/json' },
      });
    await assert.rejects(
      apiRequest('/summary/search/list/new', { method: 'POST', body: '{}' }, h.manager),
      (err) => err.httpStatus === 429 && err.transportStatus === 401,
    );

    // Earlier call (lower seq) finishes with success -> must NOT clear newer rejection
    releaseSlowSuccess();
    await slowSuccessPromise;
    const healthStillRejected = await callHealth(handler);
    assert.equal(healthStillRejected.json.authenticated, false);
    assert.equal(healthStillRejected.json.auth_reason, 'upstream_rejected');
    // Must not mark search quota exhausted because transport 401 took precedence over body 429
    assert.equal(healthStillRejected.json.accounts[0].search_quota.status, 'available');

    // Fresh call (higher seq) succeeds -> clears rejection (still frozen clock!)
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ success: true, data: { ok: true } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    await apiRequest('/summary/search/list/new', { method: 'POST', body: '{}' }, h.manager);
    const healthCleared = await callHealth(handler);
    assert.equal(healthCleared.json.authenticated, true);
    assert.equal(healthCleared.json.auth_reason, null);

    // 5. Stale credential generation: failure from old token after re-login must NOT mark upstream_rejected
    let rejectOldCredCall;
    const oldCredPromise = h.manager.executeWithFailover(
      'search',
      () => new Promise((_, reject) => {
        rejectOldCredCall = () => {
          const err = new Error('E_UPSTREAM_HTTP: HTTP 401: stale token');
          err.httpStatus = 401;
          err.transportStatus = 401;
          reject(err);
        };
      }),
    );

    // User re-logs in -> Desktop now carries a newer token for acc_a
    const tokenA2 = makeFakeJwt({ user_id: 'acc_a', nickname: '主账号', mobile: '13800001234', exp: nowSec + 30 * 86400 });
    h.setDesktop({
      appRunning: true,
      candidates: [{ userId: 'acc_a', token: tokenA2, exp: nowSec + 30 * 86400, nickname: '主账号', phoneLast4: '1234' }],
    });
    rejectOldCredCall();
    await assert.rejects(oldCredPromise, /HTTP 401/);
    const healthAfterStaleCred = await callHealth(handler);
    assert.equal(healthAfterStaleCred.json.authenticated, true);
    assert.equal(healthAfterStaleCred.json.auth_reason, null);

    // 6. Reverse sequence order: an older call failing with auth AFTER a newer call already succeeded must NOT mark rejection
    let rejectOlderCall;
    const olderCallPromise = h.manager.executeWithFailover(
      'search',
      () => new Promise((_, reject) => {
        rejectOlderCall = () => {
          const err = new Error('E_UPSTREAM_HTTP: HTTP 401: late failure');
          err.httpStatus = 401;
          err.transportStatus = 401;
          reject(err);
        };
      }),
    );
    await apiRequest('/summary/search/list/new', { method: 'POST', body: '{}' }, h.manager);
    rejectOlderCall();
    await assert.rejects(olderCallPromise, /HTTP 401/);
    const healthAfterLateFail = await callHealth(handler);
    assert.equal(healthAfterLateFail.json.authenticated, true);
    assert.equal(healthAfterLateFail.json.auth_reason, null);

    // 7. Plain HTTP 403 (single-document permission denial) does NOT set upstream_rejected
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ message: 'Forbidden' }), {
        status: 403,
        headers: { 'Content-Type': 'application/json' },
      });
    await assert.rejects(
      apiRequest('/summary/detail/doc_403/true?system=false', { quotaType: 'read' }, h.manager),
      /E_UPSTREAM_HTTP: HTTP 403/,
    );
    const healthAfter403 = await callHealth(handler);
    assert.equal(healthAfter403.json.authenticated, true);
    assert.equal(healthAfter403.json.auth_reason, null);
    assert.equal(healthAfter403.json.upstream_auth_rejected, null);
    assert.equal(healthAfter403.json.status, 'ready');

    // 8. Per-account rejection isolation & automatic recovery on token rotation:
    //    Account A rejected -> Account B succeeds -> A's rejection stays -> A rotates token -> /health recovers immediately without waiting for a new call
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: '备账号', exp: nowSec + 15 * 86400 });
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 15 * 86400, nickname: '备账号' }] });
    h.manager.syncAccounts();
    h.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA2, exp: nowSec + 30 * 86400, nickname: '主账号', phoneLast4: '1234' }] });
    h.manager.syncAccounts();

    globalThis.fetch = async (_url, init) => {
      if (init.headers.Authorization === `Bearer ${tokenA2}`) {
        return new Response(JSON.stringify({ success: false, message: '用户状态发生变更，刷新 token' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ success: true, data: { from: 'B' } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    // Account A fails with auth
    await assert.rejects(
      apiRequest('/summary/search/list/new', { method: 'POST', body: '{}' }, h.manager),
      /用户状态发生变更，刷新 token/,
    );
    // Account B succeeds -> must NOT clear Account A's rejection
    const bRes = await apiRequest('/summary/search/list/new', { method: 'POST', body: '{}', preferredUserId: 'acc_b' }, h.manager);
    assert.deepEqual(bRes, { from: 'B' });

    const healthAfterBSuccess = await callHealth(handler);
    assert.equal(healthAfterBSuccess.json.authenticated, false);
    assert.equal(healthAfterBSuccess.json.auth_reason, 'upstream_rejected');
    assert.deepEqual(healthAfterBSuccess.json.upstream_auth_rejected, {
      rejected_at: '2026-12-07T10:00:00.000Z',
      user_id: 'acc_a',
      reason: 'upstream_rejected',
    });
    assert.equal('cred_fp' in healthAfterBSuccess.json.upstream_auth_rejected, false);

    // User re-logs into Account A with a new token -> /health recovers immediately without another upstream call
    const tokenA3 = makeFakeJwt({ user_id: 'acc_a', nickname: '主账号', mobile: '13800001234', exp: nowSec + 40 * 86400 });
    h.setDesktop({
      appRunning: true,
      candidates: [{ userId: 'acc_a', token: tokenA3, exp: nowSec + 40 * 86400, nickname: '主账号', phoneLast4: '1234' }],
    });
    const healthAfterRotation = await callHealth(handler);
    assert.equal(healthAfterRotation.json.authenticated, true);
    assert.equal(healthAfterRotation.json.auth_reason, null);
    assert.equal(healthAfterRotation.json.upstream_auth_rejected, null);
    assert.equal(healthAfterRotation.json.status, 'ready');
  } finally {
    globalThis.fetch = origFetch;
    h.cleanup();
  }
});

test('get_recording_status concurrent pair keeps original retry order while recording auth rejection on either leg', async () => {
  const startMs = Date.parse('2026-12-07T10:00:00Z');
  const origFetch = globalThis.fetch;

  // Case A: counts returns ambiguous_retry, preview returns auth rejection ->
  // preserves original error order (ambiguous_retry reported) AND records Account A's upstream_rejected
  const hA = makeTestHarness(startMs);
  try {
    const nowSec = Math.floor(startMs / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 20 * 86400 });
    hA.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 20 * 86400 }] });

    globalThis.fetch = async (url) => {
      if (String(url).includes('/booked/count/list')) {
        return new Response(JSON.stringify({ success: false, message: '无查看权限或额度已达上限' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ success: false, message: '用户状态发生变更，刷新 token' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    await assert.rejects(
      getRecordingStatus({ meeting_scope: 'personal' }, apiRequest, hA.manager),
      /无查看权限或额度已达上限/,
    );
    const stA = await authStatus({}, hA.manager);
    assert.equal(stA.authenticated, false);
    assert.equal(stA.auth_reason, 'upstream_rejected');
    assert.deepEqual(stA.upstream_auth_rejected, {
      rejected_at: '2026-12-07T10:00:00.000Z',
      user_id: 'acc_a',
      reason: 'upstream_rejected',
    });
  } finally {
    globalThis.fetch = origFetch;
    hA.cleanup();
  }

  // Case B: two accounts (A primary, B fallback); on A, counts fails with quota (429) and pending preview fails with transport 401 ->
  // still fails over to B and succeeds, while A's rejection record is preserved (B's success does not clear A)
  const hB = makeTestHarness(startMs);
  try {
    const nowSec = Math.floor(startMs / 1000);
    const tokenA = makeFakeJwt({ user_id: 'acc_a', nickname: 'A', exp: nowSec + 25 * 86400 });
    const tokenB = makeFakeJwt({ user_id: 'acc_b', nickname: 'B', exp: nowSec + 20 * 86400 });
    hB.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_b', token: tokenB, exp: nowSec + 20 * 86400 }] });
    hB.manager.syncAccounts();
    hB.setDesktop({ appRunning: true, candidates: [{ userId: 'acc_a', token: tokenA, exp: nowSec + 25 * 86400 }] });
    hB.manager.syncAccounts();

    let releasePreview401;
    const previewSettled = new Promise((resolve) => { releasePreview401 = resolve; });
    globalThis.fetch = async (url, init) => {
      const u = String(url);
      if (init.headers.Authorization === `Bearer ${tokenA}`) {
        if (u.includes('/booked/count/list')) {
          return new Response(JSON.stringify({ message: 'Too Many Requests' }), {
            status: 429,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        await previewSettled;
        return new Response(JSON.stringify({ message: 'Unauthorized' }), {
          status: 401,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      const body = u.includes('/booked/count/list') ? { source_account: 'B', total: 2 } : { source_account: 'B', items: [] };
      return new Response(JSON.stringify({ success: true, data: body }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const resB = await getRecordingStatus({ meeting_scope: 'personal' }, apiRequest, hB.manager);
    assert.equal(resB.counts.source_account, 'B');
    assert.equal(resB.preview.source_account, 'B');

    releasePreview401();
    await new Promise((r) => setTimeout(r, 10));

    const stB = await authStatus({}, hB.manager);
    assert.equal(stB.authenticated, false);
    assert.equal(stB.auth_reason, 'upstream_rejected');
    assert.deepEqual(stB.upstream_auth_rejected, {
      rejected_at: '2026-12-07T10:00:00.000Z',
      user_id: 'acc_a',
      reason: 'upstream_rejected',
    });
    assert.equal(stB.accounts.find((a) => a.user_id === 'acc_a').search_quota.status, 'exhausted');
  } finally {
    globalThis.fetch = origFetch;
    hB.cleanup();
  }
});

test('lane269 r5) success:true keeps business status codes; auth text on success is ignored', () => {
  assert.equal(
    classifyUpstreamError({ httpStatus: 200, transportStatus: 200, upstreamBody: { success: true, status_code: 429 } }),
    'quota',
  );
  assert.equal(
    classifyUpstreamError({ httpStatus: 200, transportStatus: 200, upstreamBody: { success: true, message: '用户状态发生变更，刷新 token' } }),
    'none',
  );
  assert.equal(
    classifyUpstreamError({ httpStatus: 401, transportStatus: 401, upstreamBody: { status_code: 429 } }),
    'auth',
  );
});

test('get_document include_image_urls extracts img URLs in a single upstream call and stays off by default', async () => {
  assert.equal(TOOLS.get_document.inputSchema.properties.include_image_urls.default, false);

  const html = [
    '<p>正文段落</p>',
    '<img src="https://mmbiz.qpic.cn/a.png?wx_fmt=png&amp;tp=webp" alt="chart 1" />',
    '<img data-src=\'https://mmbiz.qpic.cn/b.jpg?wx_fmt=jpeg\' />',
    '<img src="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=" data-src="https://mmbiz.qpic.cn/c.png" />',
    '<img src="https://mmbiz.qpic.cn/a.png?wx_fmt=png&amp;tp=webp" />',
  ].join('');

  let upstreamCalls = 0;
  const fakeRequest = async (apiPath) => {
    upstreamCalls += 1;
    assert.match(apiPath, /\/summary\/detail\//);
    return {
      doc_id: 'wx_img_doc_1',
      title: '公众号含图文章',
      content: '纯文本正文内容',
      original_text: html,
    };
  };

  // With include_image_urls=true: single upstream call, returns deduplicated decoded image_urls without raw HTML
  const withImgs = await getDocument(
    { doc_id: 'wx_img_doc_1', include_image_urls: true },
    fakeRequest,
  );
  assert.equal(upstreamCalls, 1);
  assert.equal(withImgs.text, '纯文本正文内容');
  assert.equal('original_text' in withImgs, false);
  assert.deepEqual(withImgs.image_urls, [
    'https://mmbiz.qpic.cn/a.png?wx_fmt=png&tp=webp',
    'https://mmbiz.qpic.cn/b.jpg?wx_fmt=jpeg',
    'https://mmbiz.qpic.cn/c.png',
  ]);

  // Default (include_image_urls omitted) on a fresh doc_id: omits image_urls completely
  let defaultCalls = 0;
  const withoutImgs = await getDocument(
    { doc_id: 'wx_img_doc_default_off' },
    async () => {
      defaultCalls += 1;
      return { doc_id: 'wx_img_doc_default_off', content: '纯文本', original_text: html };
    },
  );
  assert.equal(defaultCalls, 1);
  assert.equal('image_urls' in withoutImgs, false);

  // Empty or missing original_text returns [] when include_image_urls=true
  const noImgs = await getDocument(
    { doc_id: 'wx_img_doc_empty', include_image_urls: true },
    async () => ({ doc_id: 'wx_img_doc_empty', content: '无图正文', original_text: '<p>纯文字</p>' }),
  );
  assert.deepEqual(noImgs.image_urls, []);

  // Rejects non-boolean include_image_urls
  await assert.rejects(
    getDocument({ doc_id: 'wx_img_doc_bad', include_image_urls: 'yes' }, fakeRequest),
    /E_BAD_ARGS/,
  );

  assert.deepEqual(extractImageUrlsFromHtml(null), []);
});

test('extractImageUrlsFromHtml handles quoted > in attributes, drops only bad-entity img, and getDocument survives extractor crash', async () => {
  const html = [
    '<img alt="revenue > 10B" src="https://mmbiz.qpic.cn/gt-double.png?a=1&amp;b=2" />',
    "<img title='q1 > q0' data-src='https://mmbiz.qpic.cn/gt-single.jpg' />",
    '<img src="https://mmbiz.qpic.cn/bad-entity.png?x=&#x110000;" />',
    '<img src="https://mmbiz.qpic.cn/bad-dec.png?x=&#99999999;" />',
    '<img alt="after bad" src="https://mmbiz.qpic.cn/still-kept.png" />',
  ].join('');

  assert.deepEqual(extractImageUrlsFromHtml(html), [
    'https://mmbiz.qpic.cn/gt-double.png?a=1&b=2',
    'https://mmbiz.qpic.cn/gt-single.jpg',
    'https://mmbiz.qpic.cn/still-kept.png',
  ]);

  // If the extractor throws unexpectedly, get_document still returns text normally and omits image_urls
  const res = await getDocument(
    { doc_id: 'wx_img_doc_extract_fail', include_image_urls: true },
    async () => ({
      doc_id: 'wx_img_doc_extract_fail',
      title: '异常容错测试',
      content: '正文内容必须正常返回',
      original_text: '<img src="https://mmbiz.qpic.cn/x.png">',
    }),
    () => {
      throw new Error('simulated extractor crash');
    },
  );
  assert.equal(res.text, '正文内容必须正常返回');
  assert.equal('image_urls' in res, false);
});

test('authStatus({ read_only: true }) performs zero writes on desktop token update and expiring account', async () => {
  const baseDir = mkdtempSync(path.join(tmpdir(), 'ae-readonly-auth-status-'));
  try {
    const nowSec = Math.floor(Date.now() / 1000);

    // Scenario A: Desktop token has NEWER exp than keychain & state file -> read_only must NOT write keychain or stateFile
    const stateFileA = path.join(baseDir, 'state_a.json');
    const kcSavesA = [];
    const alertsA = [];
    const mgrA = createAccountManager({
      stateFile: stateFileA,
      nowMs: () => nowSec * 1000,
      readDesktopSnapshot: () => ({
        appRunning: true,
        candidates: [{
          userId: 'u-updated',
          nickname: 'UpdatedUser',
          phoneLast4: '1234',
          token: 'tok-new-desktop',
          exp: nowSec + 86400 * 10,
        }],
      }),
      keychain: {
        load: () => ({
          userId: 'u-updated',
          nickname: 'UpdatedUser',
          phoneLast4: '1234',
          token: 'tok-old-kc',
          exp: nowSec + 3600,
        }),
        save: (...args) => { kcSavesA.push(args); return true; },
        remove: () => true,
      },
      sendAlert: async (...args) => { alertsA.push(args); return true; },
    });
    const resA = await authStatus({ read_only: true }, mgrA);
    assert.equal(resA.status, 'ready');
    assert.equal(resA.authenticated, true);
    assert.equal(resA.read_only, true);
    assert.equal(kcSavesA.length, 0, 'read_only auth_status must not save updated token to keychain');
    assert.equal(existsSync(stateFileA), false, 'read_only auth_status must not create stateFile');
    assert.equal(alertsA.length, 0, 'read_only auth_status must not send alerts');

    // Scenario B: Account expiring within alert window & no alert sent today -> read_only must NOT create markers or alert
    const stateFileB = path.join(baseDir, 'state_b.json');
    const initialStateB = JSON.stringify({
      version: 2,
      last_used_user_id: 'u-expiring',
      accounts: {
        'u-expiring': {
          user_id: 'u-expiring',
          nickname: 'ExpiringUser',
          phone_last4: '5678',
          exp: nowSec + 3600,
          quota: { search: { exhausted_at: null }, read: { exhausted_at: null } },
          last_expiry_alert_date: null,
          updated_at: new Date(nowSec * 1000).toISOString(),
        },
      },
    }, null, 2) + '\n';
    writeFileSync(stateFileB, initialStateB, 'utf8');
    const kcSavesB = [];
    const alertsB = [];
    const mgrB = createAccountManager({
      stateFile: stateFileB,
      nowMs: () => nowSec * 1000,
      readDesktopSnapshot: () => ({ appRunning: false, candidates: [] }),
      keychain: {
        load: (uid) => uid === 'u-expiring' ? ({
          userId: 'u-expiring',
          nickname: 'ExpiringUser',
          phoneLast4: '5678',
          token: 'tok-expiring',
          exp: nowSec + 3600,
        }) : null,
        save: (...args) => { kcSavesB.push(args); return true; },
        remove: () => true,
      },
      sendAlert: async (...args) => { alertsB.push(args); return true; },
    });
    const resB = await authStatus({ read_only: true }, mgrB);
    await new Promise((r) => setTimeout(r, 50));
    assert.equal(resB.status, 'ready');
    assert.equal(resB.authenticated, true);
    assert.equal(resB.read_only, true);
    assert.equal(kcSavesB.length, 0);
    assert.equal(alertsB.length, 0, 'read_only auth_status must not fire expiring-account alert');
    assert.equal(readFileSync(stateFileB, 'utf8'), initialStateB, 'stateFileB must remain byte-unchanged');
    assert.equal(existsSync(path.join(baseDir, 'alphaengine_alert_markers')), false, 'alert markers dir must not be created');
    assert.deepEqual(readdirSync(baseDir).sort(), ['state_b.json']);
  } finally {
    rmSync(baseDir, { recursive: true, force: true });
  }
});
