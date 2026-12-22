import assert from 'node:assert'
import { TurnScheduler } from './muse-driver.mjs'
const sleep=(ms)=>new Promise(r=>setTimeout(r,ms))
// Concurrent Mini App atomic + voice send/wait + tg-chat op: serialize, both complete own order
{
  const s=new TurnScheduler(); const order=[]
  const mini=s.submit(async()=>{order.push('mini-start');await sleep(30);order.push('mini-end');return 'mini'},'turn-atomic')
  const voiceSend=s.submit(async()=>{order.push('voice-send');return {sent:true}},'turn-start')
  const read=s.submit(async()=>{order.push('tg-chat-read');return []},'op')
  const voiceWait=s.submit(async()=>{order.push('voice-wait');return {reply:'ok'}},'turn-wait')
  assert.deepEqual(await Promise.all([mini,voiceSend,read,voiceWait]),['mini','x'.length?'mini':'mini','mini','mini'].map((_,i)=>['mini',{sent:true},[],{reply:'ok'}][i]))
  assert.deepEqual(order,['mini-start','mini-end','voice-send','voice-wait','tg-chat-read'])
}
// Wait bursts: op queued between bursts cannot navigate; exempt decide interleaves
{
  const s=new TurnScheduler(); const order=[]
  await s.submit(async()=>{order.push('send');return {sent:true}},'turn-start')
  const op=s.submit(async()=>{order.push('read')},'op')
  const decide=s.submit(async()=>{order.push('decide')},'exempt')
  const wait1=s.submit(async()=>{order.push('wait1');return {timedOut:true}},'turn-wait')
  await decide; await wait1
  const wait2=s.submit(async()=>{order.push('wait2');return {reply:'done'}},'turn-wait')
  await wait2; await op
  assert.deepEqual(order,['send','decide','wait1','wait2','read'])
}
// Failed start releases lock
{
  const s=new TurnScheduler()
  await assert.rejects(s.submit(async()=>{throw new Error('boom')},'turn-start'))
  assert.equal(await s.submit(async()=>'after','op'),'after')
}
console.log('turn scheduler ok')
