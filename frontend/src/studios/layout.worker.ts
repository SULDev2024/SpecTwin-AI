import {layoutGraph,type LayoutInput} from './layout';
self.onmessage=(event:MessageEvent<LayoutInput>)=>{try{self.postMessage({ok:true,...layoutGraph(event.data)});}catch{self.postMessage({ok:false});}};
