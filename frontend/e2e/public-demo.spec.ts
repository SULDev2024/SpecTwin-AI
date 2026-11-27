import {test,expect} from '@playwright/test';
import {mkdir} from 'node:fs/promises';
test.beforeEach(async({page})=>{
 await page.addInitScript(()=>{if(!localStorage.getItem('spectwin-language'))localStorage.setItem('spectwin-language','en');});
 page.on('pageerror',error=>{throw error;});
});
test('organizer-free startup, public workspaces and all foundation pages',async({page,request})=>{
 const workspaces=await(await request.get('/api/v1/workbench/workspaces')).json();
 expect(workspaces.map((w:{key:string})=>w.key)).toEqual(['synthetic','local']);
 expect((await request.get('/api/v1/workbench/workspaces/latest')).status()).toBe(404);
 expect((await request.get('/api/v1/workbench/workspaces/pilot')).status()).toBe(404);
 await mkdir('../docs/artifacts/public-validation/screenshots',{recursive:true});
 for(const route of ['/','/documents','/investigations','/findings','/graphs','/verifications','/simulations','/evidence','/corrections','/reports','/settings']){
  await page.goto(route);await expect(page.locator('h1')).toBeVisible();
  await expect(page.getByRole('combobox',{name:'Workspace',exact:true})).toHaveValue('synthetic');
  await page.screenshot({path:`../docs/artifacts/public-validation/screenshots/${route.replaceAll('/','')||'overview'}.png`,fullPage:true});
 }
});
test('actual synthetic mathematical and behavioral demonstrations',async({page})=>{
 await page.goto('/verifications');
 await page.locator('.demo-case-select select').selectOption('numerical');
 await expect(page.locator('.formal-status-strip')).toContainText('UNSAT');
 await page.locator('.demo-case-select select').selectOption('simulation');
 await page.goto('/simulations');
 const next=page.getByRole('button',{name:'Next event',exact:true});await next.click();
 await expect(page.getByTestId('playback-position')).toContainText('1 /');
 await page.getByRole('button',{name:'Synchronized policy comparison',exact:true}).click();
 await expect(page.getByRole('heading',{name:'Alternative',exact:true})).toBeVisible();
});
test('synthetic investigation, evidence, correction and permissive PDF preview',async({page,request})=>{
 const data=await(await request.get('/api/v1/workbench/workspaces/synthetic')).json();
 await page.goto('/investigations');await page.locator('.demo-case-select select').selectOption('investigation');
 await expect(page.locator('.react-flow__node').first()).toBeVisible();
 await page.locator('.demo-case-select select').selectOption('simulation');
 await page.goto('/evidence/'+data.passports[0].passport_id);await expect(page.locator('.dimension-grid article')).toHaveCount(8);
 await page.goto('/corrections/'+data.corrections[0].correction_id);await expect(page.locator('.unified-diff')).toBeVisible();
 await page.goto('/reports/'+data.reports[0].metadata.report_id);
 await page.getByRole('button',{name:'PDF preview',exact:true}).click();
 const preview=page.getByRole('img',{name:'PDF preview · 1'});await expect(preview).toBeVisible();
 await expect.poll(()=>preview.evaluate(n=>(n as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
 for(const format of ['pdf','json','docx','html','md'])expect((await request.get(`/api/v1/workbench/workspaces/synthetic/reports/${data.reports[0].metadata.report_id}/download?format=${format}`)).ok()).toBeTruthy();
});
