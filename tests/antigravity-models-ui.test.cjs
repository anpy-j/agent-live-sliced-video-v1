// Temporary settings fixture only: no production settings or live CLI calls.
const {chromium}=require('playwright');
const http=require('node:http'),fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const root=path.resolve(__dirname,'..');
let browser,refreshQueries=[];
const errors=[],saves=[];
const settings={
  ai_provider:'antigravity',
  ai_model:'saved-antigravity-model',
  engine_path:'fixture',
  ai_engine:'llm',
  ai_models:{
    antigravity:[
      {id:'auto',name:'默认配置'},
      {id:'gemini-4-neon-high',name:'Gemini Neon (High)'},
      {id:'claude-opus-5-5-high',name:'Claude Opus 5.5 (High)'},
    ],
    workbuddy:[{id:'auto',name:'自动选择'},{id:'glm-5.3',name:'GLM-5.3'}],
    codex:[{id:'auto',name:'默认配置'},{id:'gpt-fixture',name:'GPT Fixture'}],
    api:[{id:'api-fixture',name:'API Fixture'}],
  },
  ai_model_catalogs:{
    antigravity:{source:'builtin',count:3,cli_found:true,confirmed:false},
    workbuddy:{source:'cli_desktop',count:2,cli_found:true,confirmed:true},
  },
};
const server=http.createServer(async(req,res)=>{
  const url=new URL(req.url,'http://localhost'),route=url.pathname;
  if(route.startsWith('/api/')){
    res.setHeader('Content-Type','application/json');
    if(route==='/api/settings'&&req.method==='PUT'){
      let body='';for await(const chunk of req)body+=chunk;saves.push(JSON.parse(body));return res.end('{}');
    }
    if(route==='/api/settings'){
      if(url.searchParams.get('refresh_models')==='1'){
        refreshQueries.push(url.searchParams.get('provider')||'');
        return res.end(JSON.stringify({
          ...settings,
          ai_models:{
            ...settings.ai_models,
            antigravity:[
              {id:'auto',name:'默认配置'},
              {id:'gemini-4-neon-high',name:'Gemini Neon (High)'},
              {id:'claude-opus-5-5-high',name:'Claude Opus 5.5 (High)'},
              {id:'gemini-5-new',name:'Gemini 5 New'},
            ],
          },
          ai_model_catalogs:{
            ...settings.ai_model_catalogs,
            antigravity:{source:'cli',count:4,cli_found:true,confirmed:true},
          },
        }));
      }
      return res.end(JSON.stringify(settings));
    }
    if(route==='/api/ai/access')return res.end(JSON.stringify({codex:{available:false,logged_in:false,login:{status:'idle'}},api:{api_key_configured:false}}));
    return res.end('{}');
  }
  const file=path.join(root,'web',route==='/'?'index.html':route);
  if(!file.startsWith(path.join(root,'web')+path.sep)||!fs.existsSync(file)){res.statusCode=404;return res.end();}
  res.setHeader('Content-Type',({'.html':'text/html','.css':'text/css','.js':'text/javascript'})[path.extname(file)]||'text/plain');
  res.end(fs.readFileSync(file));
});
async function run(){
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  browser=await chromium.launch({headless:true,...(process.env.LIVECUT_BROWSER?{executablePath:process.env.LIVECUT_BROWSER}:process.platform==='win32'?{channel:'msedge'}:{})});
  const page=await browser.newPage({viewport:{width:1280,height:1000}});
  page.on('pageerror',e=>errors.push(e.message));
  const origin='http://127.0.0.1:'+server.address().port;
  await page.goto(origin+'/#/settings');
  await page.locator('#aiModel').waitFor();
  assert.equal(await page.locator('#aiProvider').inputValue(),'antigravity');
  assert.equal(await page.locator('#modelRefreshRow').isVisible(),true,'Antigravity must show refresh button');
  assert.match(await page.locator('#modelCatalogStatus').textContent(),/内置参考目录.*3 个选项/);
  assert.equal(await page.locator('#aiModel').inputValue(),'saved-antigravity-model');

  await page.locator('#fallbackProvider').selectOption('antigravity');
  assert.equal(await page.locator('#fallbackModel option[value="gemini-4-neon-high"]').count(),1);

  await page.locator('#refreshModels').click();
  await page.locator('#aiModel option[value="gemini-5-new"]').waitFor({state:'attached'});
  assert.deepEqual(refreshQueries,['antigravity']);
  assert.equal(await page.locator('#fallbackModel option[value="gemini-5-new"]').count(),1,'Fallback selector must share refreshed Antigravity models');
  assert.match(await page.locator('#modelCatalogStatus').textContent(),/Antigravity CLI 模型目录.*4 个选项/);

  await page.locator('#aiModel').selectOption('gemini-5-new');
  await page.locator('#settingsForm button[type="submit"]').click();
  await page.waitForFunction(()=>document.querySelector('#toast').textContent==='设置已保存');
  assert.equal(saves.at(-1).ai_provider,'antigravity');
  assert.equal(saves.at(-1).ai_model,'gemini-5-new');

  await page.locator('#aiProvider').selectOption('codex');
  assert.equal(await page.locator('#modelRefreshRow').isVisible(),false);
  await page.locator('#aiProvider').selectOption('antigravity');
  assert.equal(await page.locator('#modelRefreshRow').isVisible(),true);
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({passed:true,refreshQueries,savedModel:saves.at(-1).ai_model}));
}
run().catch(e=>{console.error(e);process.exitCode=1}).finally(async()=>{server.closeAllConnections();server.close();await browser?.close()});
