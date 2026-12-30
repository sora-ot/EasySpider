// Browser fixture for test_ai_studio_ui_libraries.py. Only synthetic, in-memory state.
(() => {
  const {library, case: scenario} = document.currentScript.dataset;
  const doc = Math.random().toString(36).slice(2);
  const log = state => fetch("/audit", {
    method: "POST", body: JSON.stringify({doc, state}), keepalive: true
  }).catch(() => {});
  const departments = ["运营组", "研发一组", "研发二组", "服务组"];
  const warehouses = Array.from({length: 120}, (_, i) => "仓库" + String(i+1).padStart(3, "0"));
  const regions = ["华东", "华北"].map((area, i) => ({
    label: area, value: area,
    children: (i ? ["河北", "山西"] : ["浙江", "安徽"]).map(province => ({
      label: province, value: province,
      children: ({"河北":["石家庄"], "山西":["太原"], "浙江":["杭州","宁波"], "安徽":["芜湖","合肥"]})[province]
        .map(value => ({value, label:value}))
    }))
  }));
  const records = Array.from({length: 8}, (_, i) => ({
    key:i+1, id:"R"+String(i+1).padStart(2,"0"), amount:107+i*7
  }));
  const state = {
    department:"", urgent:false, note:"", open:false, page:1, shown:1, rows:records.slice(0,3),
    location:[], date:"", store:"", code:"", departments, warehouses, regions
  };
  let update = () => {};
  const refresh = () => {
    update();
    if (scenario === "form" && state.open) log([state.department, state.urgent ? "是" : "否", state.note]);
    if (scenario === "calendar") log([state.location.join("/"), state.date]);
    if (scenario === "search") log([state.store, state.code]);
  };
  function selectStore(value) {
    state.store = value;
    state.code = "K-" + (300 - Number(value.slice(-3)));
    refresh();
  }
  let pending;
  function turn(n) {
    state.page = n;
    update();
    clearTimeout(pending);
    pending = setTimeout(() => {
      state.rows = records.slice((n-1)*3, n*3);
      state.shown = n;
      update();
      log(n);
    }, 520);
  }
  if (library === "element") {
    const templates = {
      form: `<main><h2>工单预览</h2>
        <section><label>部门</label><el-select v-model="department" placeholder="请选择部门">
          <el-option v-for="d in departments" :key="d" :label="d" :value="d"/></el-select></section>
        <section>加急 <el-switch v-model="urgent"/></section>
        <section><label>备注</label><el-input v-model="note" placeholder="请输入备注"/></section>
        <el-button type="primary" @click="preview">预览</el-button>
        <el-dialog title="预览结果" append-to-body :visible.sync="open">
          <p>部门 <b>{{department}}</b></p><p>加急 <b>{{urgent?'是':'否'}}</b></p><p>备注 <b>{{note}}</b></p>
        </el-dialog></main>`,
      pages: `<main><h2>订单列表</h2><p role="status">{{page===shown?'已加载第'+shown+'页':'加载中'}}</p>
        <el-table :data="rows" row-key="id"><el-table-column prop="id" label="编号"/>
        <el-table-column prop="amount" label="金额"/></el-table>
        <el-pagination background layout="prev,pager,next" :total="8" :page-size="3"
          :current-page="page" @current-change="turn"/></main>`,
      calendar: `<main><h2>预约时间</h2>
        <section><label>地区</label><el-cascader placeholder="选择地区" v-model="location"
          :options="regions" @change="refresh"/></section>
        <section><label>日期</label><el-date-picker type="date" v-model="date" :default-value="initialDate"
          value-format="yyyy-MM-dd" placeholder="选择日期" @change="refresh"/></section>
        <h3>已选结果</h3><output>地区 <b>{{location.join('/')}}</b></output><output>日期 <b>{{date}}</b></output></main>`,
      search: `<main><h2>仓库查询</h2><label>仓库</label><el-select filterable v-model="store"
        placeholder="输入仓库名称" @change="selectStore">
        <el-option v-for="w in warehouses" :key="w" :label="w" :value="w"/></el-select>
        <h3>已选结果</h3><output>仓库 <b>{{store}}</b></output><output>库位码 <b>{{code}}</b></output></main>`
    };
    new Vue({el:"#app", template:templates[scenario], data:() => state,
      computed:{initialDate:() => new Date(2030,1,1)},
      methods:{turn, refresh, selectStore, preview(){this.open=true;refresh();}}});
  } else {
    const h = React.createElement, root = ReactDOM.createRoot(document.getElementById("app"));
    const {Select,Switch,Input,Button,Modal,Table,Cascader,DatePicker,ConfigProvider} = antd;
    const opts = items => items.map(value => ({label:value,value}));
    const section = (name, control) => h("section",null,h("label",null,name),control);
    const output = (name, value) => h("output",null,name+" ",h("b",null,value));
    const set = (k,v) => {state[k]=v;refresh();};
    const content = {
      form: () => h("main",null,h("h2",null,"工单预览"),
        section("部门",h(Select,{style:{width:230},options:opts(departments),placeholder:"请选择部门",
          onChange:v=>set("department",v)})),
        section("加急",h(Switch,{checked:state.urgent,onChange:v=>set("urgent",v)})),
        section("备注",h(Input,{placeholder:"请输入备注",value:state.note,onChange:e=>set("note",e.target.value)})),
        h(Button,{type:"primary",onClick:()=>set("open",true)},"预览"),
        h(Modal,{open:state.open,title:"预览结果",footer:null,onCancel:()=>set("open",false)},
          output("部门",state.department),output("加急",state.urgent?"是":"否"),output("备注",state.note))),
      pages: () => h("main",null,h("h2",null,"订单列表"),
        h("p",{role:"status"},state.page===state.shown?"已加载第"+state.shown+"页":"加载中"),
        h(Table,{dataSource:state.rows,columns:[{title:"编号",dataIndex:"id"},{title:"金额",dataIndex:"amount"}],
          pagination:{pageSize:3,total:8,current:state.page,onChange:turn}})),
      calendar: () => h("main",null,h("h2",null,"预约时间"),
        section("地区",h(Cascader,{options:regions,placeholder:"选择地区",onChange:v=>set("location",v||[])})),
        section("日期",h(DatePicker,{defaultPickerValue:dayjs("2030-02-01"),placeholder:"选择日期",
          onChange:(_,v)=>set("date",v)})),
        h("h3",null,"已选结果"),output("地区",state.location.join("/")),output("日期",state.date)),
      search: () => h("main",null,h("h2",null,"仓库查询"),
        section("仓库",h(Select,{showSearch:true,style:{width:230},placeholder:"输入仓库名称",
          options:opts(warehouses),onChange:selectStore})),
        h("h3",null,"已选结果"),output("仓库",state.store),output("库位码",state.code))
    };
    update = () => root.render(h(ConfigProvider,null,content[scenario]()));
    update();
  }
  log(scenario==="pages" ? 1 : "ready");
})();
